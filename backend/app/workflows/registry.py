"""The workflows the chat graph routes to. Add a new workflow here.

The router asks the model to choose one of these for each message, from their
descriptions (see app/workflows/router.py).
"""

from app.workflows import analytics, crm, knowledge, report
from app.workflows.base import Workflow

WORKFLOWS: tuple[Workflow, ...] = (
    knowledge.WORKFLOW,
    analytics.WORKFLOW,
    crm.WORKFLOW,
    report.WORKFLOW,
)
