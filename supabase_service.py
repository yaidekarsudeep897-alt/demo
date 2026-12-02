import logging
from typing import Any, Optional

from config import Config

try:
    from supabase import Client, create_client
except ImportError:
    Client = Any
    create_client = None


logger = logging.getLogger(__name__)


class SupabaseService:
    def __init__(self) -> None:
        self.url = Config.SUPABASE_URL
        self.anon_key = Config.SUPABASE_ANON_KEY
        self.service_role_key = Config.SUPABASE_SERVICE_ROLE_KEY
        self._admin: Optional[Client] = None
        self._public: Optional[Client] = None

    @property
    def configured(self) -> bool:
        return bool(self.url and self.anon_key)

    def public_client(self) -> Optional[Client]:
        if not self.configured or create_client is None:
            return None
        if self._public is None:
            self._public = create_client(self.url, self.anon_key)
        return self._public

    def admin_client(self) -> Optional[Client]:
        if not self.url or not self.service_role_key or create_client is None:
            return None
        if self._admin is None:
            self._admin = create_client(self.url, self.service_role_key)
        return self._admin

    def health(self) -> dict:
        if not self.configured:
            return {"status": "not_configured", "connected": False}
        try:
            client = self.public_client()
            if client is None:
                return {"status": "sdk_missing", "connected": False}
            client.table("states").select("id").limit(1).execute()
            return {"status": "healthy", "connected": True}
        except Exception as exc:
            logger.warning("Supabase health check failed: %s", exc)
            return {"status": "unhealthy", "connected": False, "error": str(exc)}

    def sign_up_citizen(self, email: str, password: str, metadata: dict) -> dict:
        client = self.public_client()
        if client is None:
            return {"created": False, "configured": False}
        try:
            response = client.auth.sign_up({
                "email": email,
                "password": password,
                "options": {"data": {"role": "citizen", **metadata}},
            })
            user = getattr(response, "user", None)
            if user is None:
                if isinstance(response, dict):
                    user = response.get("user")
            user_id = getattr(user, "id", None) if user is not None else None
            if user_id is None and isinstance(user, dict):
                user_id = user.get("id")
            return {"created": bool(user_id), "configured": True, "user_id": user_id}
        except Exception as exc:
            logger.info("Supabase citizen sign-up rejected: %s", exc)
            return {"created": False, "configured": True, "error": str(exc)}


supabase_service = SupabaseService()
