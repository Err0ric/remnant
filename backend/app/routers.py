"""Every API router, registered in the order requests are matched.

The order is part of the API: where two routes can match one request, or a path has no
route for a method (the `Allow` header of the 405), the first one registered answers.
"""

from fastapi import FastAPI

from app.api.addresses import router as addresses_router
from app.api.admin_change import router as admin_change_router
from app.api.ai import late_router as ai_late_router
from app.api.ai import router as ai_router
from app.api.ai_agents import person_router as ai_person_router
from app.api.ai_agents import router as ai_agents_router
from app.api.ai_inventory import router as ai_inventory_router
from app.api.ai_watch import router as ai_watch_router
from app.api.ai_watch import summary_router as ai_watch_summary_router
from app.api.alert_items import router as alert_items_router
from app.api.alerts import router as alerts_router
from app.api.app_rows import router as app_rows_router
from app.api.around import router as around_router
from app.api.ask import router as ask_router
from app.api.audit import router as audit_router
from app.api.auth import router as auth_router
from app.api.browser_extension import public_router as browser_extension_public
from app.api.browser_extension import router as browser_extension_router
from app.api.client_errors import router as client_errors_router
from app.api.dashboard_sections import router as dashboard_sections_router
from app.api.dashboards import router as dashboards_router
from app.api.enrichment import router as enrichment_router
from app.api.entities import router as entities_router
from app.api.explain import router as explain_router
from app.api.groups import router as groups_router
from app.api.handoff import router as handoff_router
from app.api.health_page import router as health_page_router
from app.api.identities import router as identities_router
from app.api.integrity import router as integrity_router
from app.api.inventory import router as inventory_router
from app.api.library import router as library_router
from app.api.live import router as live_router
from app.api.live_tab import router as live_tab_router
from app.api.m365 import router as m365_router
from app.api.mcp import router as mcp_router
from app.api.meta import router as meta_router
from app.api.otlp import router as otlp_router
from app.api.overview import router as overview_router
from app.api.pins import router as pins_router
from app.api.plugins import router as plugins_router
from app.api.providers import router as providers_router
from app.api.query import router as query_router
from app.api.refusals import router as refusals_router
from app.api.reports import router as reports_router
from app.api.rules import router as rules_router
from app.api.schedules import router as schedules_router
from app.api.searches import router as searches_router
from app.api.source_alerts import router as source_alerts_router
from app.api.source_connectors import router as source_connectors_router
from app.api.source_reparse import router as source_reparse_router
from app.api.source_senders import router as source_senders_router
from app.api.sources import late_router as sources_late_router
from app.api.sources import router as sources_router
from app.api.sso_settings import router as sso_settings_router
from app.api.templates import router as templates_router
from app.api.timeline import router as timeline_router
from app.api.tokens import router as tokens_router
from app.api.users import router as users_router


def include_routers(app: FastAPI) -> None:
    app.include_router(meta_router, prefix="/api")
    app.include_router(client_errors_router, prefix="/api")
    app.include_router(alert_items_router, prefix="/api")
    app.include_router(auth_router, prefix="/api")
    app.include_router(query_router, prefix="/api")
    app.include_router(app_rows_router, prefix="/api")
    app.include_router(sources_router, prefix="/api")
    app.include_router(source_senders_router, prefix="/api")
    app.include_router(source_connectors_router, prefix="/api")
    app.include_router(sources_late_router, prefix="/api")
    app.include_router(source_alerts_router, prefix="/api")
    app.include_router(source_reparse_router, prefix="/api")
    app.include_router(plugins_router, prefix="/api")
    app.include_router(browser_extension_router, prefix="/api")
    app.include_router(browser_extension_public)
    app.include_router(sso_settings_router, prefix="/api")
    app.include_router(refusals_router, prefix="/api")
    app.include_router(otlp_router, prefix="/api")
    app.include_router(ai_watch_summary_router, prefix="/api")
    app.include_router(ai_router, prefix="/api")
    app.include_router(ai_watch_router, prefix="/api")
    app.include_router(ai_late_router, prefix="/api")
    app.include_router(ai_agents_router, prefix="/api")
    app.include_router(ai_inventory_router, prefix="/api")
    app.include_router(ai_person_router, prefix="/api")
    app.include_router(mcp_router, prefix="/api")
    app.include_router(entities_router, prefix="/api")
    app.include_router(enrichment_router, prefix="/api")
    app.include_router(identities_router, prefix="/api")
    app.include_router(users_router, prefix="/api")
    app.include_router(groups_router, prefix="/api")
    app.include_router(tokens_router, prefix="/api")
    app.include_router(searches_router, prefix="/api")
    app.include_router(providers_router, prefix="/api")
    app.include_router(ask_router, prefix="/api")
    app.include_router(templates_router, prefix="/api")
    app.include_router(rules_router, prefix="/api")
    app.include_router(explain_router, prefix="/api")
    app.include_router(alerts_router, prefix="/api")
    app.include_router(schedules_router, prefix="/api")
    app.include_router(dashboards_router, prefix="/api")
    app.include_router(pins_router, prefix="/api")
    app.include_router(dashboard_sections_router, prefix="/api")
    app.include_router(m365_router, prefix="/api")
    app.include_router(overview_router, prefix="/api")
    app.include_router(health_page_router, prefix="/api")
    app.include_router(handoff_router, prefix="/api")
    app.include_router(integrity_router, prefix="/api")
    app.include_router(addresses_router, prefix="/api")
    app.include_router(inventory_router, prefix="/api")
    app.include_router(around_router, prefix="/api")
    app.include_router(admin_change_router, prefix="/api")
    app.include_router(library_router, prefix="/api")
    app.include_router(live_router, prefix="/api")
    app.include_router(live_tab_router, prefix="/api")
    app.include_router(timeline_router, prefix="/api")
    app.include_router(audit_router, prefix="/api")
    app.include_router(reports_router, prefix="/api")
