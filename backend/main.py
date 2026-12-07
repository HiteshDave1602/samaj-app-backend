import asyncio
from contextlib import asynccontextmanager

import sentry_sdk
from fastapi import Depends, FastAPI
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.orm import Session

from auth.api import router as auth_router
from auth.deps import log_denied
from cityadmin.content.api import router as content_router
from cityadmin.family_addition.api import router as family_addition_router
from cityadmin.matrimony.api import router as matrimony_router
from cityadmin.member_approval.api import router as member_approval_router
from cityadmin.member_export.api import router as member_export_router
from cityadmin.member_import.api import router as member_import_router
from cityadmin.panchang import fetch as panchang_fetch
from cityadmin.panchang.api import router as panchang_router
from cityadmin.requests.api import router as admin_requests_router
from core import guard, media
from core.admission import AdmissionLimit
from core.config import settings
from core.database import get_db
from member.auth.api import router as member_auth_router
from member.biodata_request.api import router as member_biodata_request_router
from member.directory.api import router as member_directory_router
from member.family.api import router as member_family_router
from member.feed.api import router as member_feed_router
from member.matrimony.api import router as member_matrimony_router
from member.news.api import router as member_news_router
from member.notification.api import router as member_notification_router
from member.panchang.api import router as member_panchang_router
from member.profile.api import router as member_profile_router
from superadmin.audit_log.api import router as audit_log_router
from superadmin.city.api import router as city_router
from superadmin.city_admin.api import router as city_admin_router
from superadmin.content.api import router as superadmin_content_router
from superadmin.audit_log.curd import Denied
from superadmin.family_addition.api import router as superadmin_family_addition_router
from superadmin.matrimony.api import router as superadmin_matrimony_router
from superadmin.member.api import router as superadmin_member_router
from superadmin.member_import.api import router as superadmin_member_import_router
from superadmin.pending_member.api import router as pending_member_router
from superadmin.search.api import router as search_status_router
from search import es
import search.outbox  # noqa: F401  registers the listener that queues search-index updates with each commit

if settings.sentry_dsn:
    # FastAPI/Starlette integrations turn on by themselves: unhandled exceptions (still re-raised after guard.on_crash
    # answers 500) and logger.error/exception calls become Sentry events. No user identity or request bodies:
    # bodies carry members' mobiles, passwords and ID data.
    sentry_sdk.init(dsn=settings.sentry_dsn, environment=settings.sentry_environment,
                    data_collection={"user_info": False, "http_bodies": []},
                    traces_sample_rate=settings.sentry_traces_sample_rate)
    sentry_sdk.set_tag("app", "backend")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if es.enabled():
        es.client()  # the process's one ES client; requests share its connection pool
    # keeps the Panchang filled ahead; an advisory lock lets only one API process call the provider
    panchang_task = asyncio.create_task(panchang_fetch.loop()) if settings.panchang_api_key else None
    yield
    if panchang_task:
        panchang_fetch.stop.set()
        panchang_task.cancel()
    es.close()


app = FastAPI(title="Samaj API", lifespan=lifespan)
# One slot fewer than the DB pool: log_denied and the feed's translation task each open a second session.
app.add_middleware(AdmissionLimit, limit=settings.db_pool_size + settings.db_max_overflow - 1)
guard.install(app)  # body size cap, one error shape, input-failure logs; after AdmissionLimit so it runs first
app.add_exception_handler(Denied, log_denied)  # cross-city / ID-document 403s go to security_event
app.include_router(auth_router)
app.include_router(city_router)
app.include_router(city_admin_router)
app.include_router(audit_log_router)
app.include_router(pending_member_router)
app.include_router(member_approval_router)
app.include_router(member_auth_router)
app.include_router(member_profile_router)
app.include_router(member_family_router)
app.include_router(member_matrimony_router)
app.include_router(member_biodata_request_router)
app.include_router(content_router)
app.include_router(family_addition_router)
app.include_router(matrimony_router)
app.include_router(panchang_router)
app.include_router(admin_requests_router)
app.include_router(member_import_router)
app.include_router(member_export_router)
app.include_router(superadmin_content_router)
app.include_router(superadmin_matrimony_router)
app.include_router(superadmin_family_addition_router)
app.include_router(superadmin_member_router)
app.include_router(superadmin_member_import_router)
app.include_router(member_feed_router)
app.include_router(member_news_router)
app.include_router(member_directory_router)
app.include_router(member_panchang_router)
app.include_router(member_notification_router)
app.include_router(search_status_router)
app.mount("/media", StaticFiles(directory=media.MEDIA_DIR), name="media")  # news/ad images; random keys


@app.get("/health")
def health(db: Session = Depends(get_db)):
    """search: off | green | yellow | red | degraded. Degraded is still up: searches are answered by Postgres."""
    db.execute(text("SELECT 1"))
    return {"status": "ok", "search": es.health()}
