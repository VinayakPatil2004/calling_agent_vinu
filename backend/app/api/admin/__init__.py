"""
Admin Operations Console FastAPI Router Package (/api/admin/*).
"""
from fastapi import APIRouter

from backend.app.api.admin.auth_users_routes import router as auth_users_router
from backend.app.api.admin.bookings_routes import router as bookings_router
from backend.app.api.admin.complaints_incidents_routes import router as complaints_incidents_router
from backend.app.api.admin.operations_routes import router as operations_router

admin_router = APIRouter(prefix="/api/admin", tags=["Admin Operations"])
admin_router.include_router(auth_users_router)
admin_router.include_router(bookings_router)
admin_router.include_router(operations_router)
admin_router.include_router(complaints_incidents_router)

__all__ = ["admin_router"]
