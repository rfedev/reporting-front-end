"""Thread-safe BigQuery client pooling, lazy SDK loading, and background pre-warming.

Eliminates repeated google.cloud.bigquery imports (~27s under endpoint EDR) and
per-operation bigquery.Client() construction (~24s over corporate TLS/VPN proxies)
by caching shared ADC credentials, Keep-Alive HTTP sessions, and pooled Client
instances across Validate, query execution, imports, previews, and audit logging.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
import sys
import threading
import warnings
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BigQueryConnectionStatus:
    """Snapshot of current BigQuery authentication and ``bigquery.jobs.create`` readiness."""

    state: str = "idle"  # "idle" | "checking" | "ready" | "denied" | "auth_error" | "unconfigured" | "error"
    project_id: Optional[str] = None
    message: str = ""
    detail: str = ""

_ENV_CONFIGURED = False
_ENV_LOCK = threading.Lock()
_BQ_MODULE: Optional[Any] = None
_BQ_MODULE_LOCK = threading.Lock()


def configure_bigquery_env() -> None:
    """Apply environment defaults that prevent metadata timeouts and noisy SDK logs."""
    global _ENV_CONFIGURED
    if _ENV_CONFIGURED:
        return
    with _ENV_LOCK:
        if _ENV_CONFIGURED:
            return
        os.environ.setdefault("NO_GCE_CHECK", "true")
        warnings.filterwarnings("ignore", category=UserWarning, module="google.auth._default")
        logging.getLogger("google.auth._default").setLevel(logging.ERROR)
        _ENV_CONFIGURED = True


def get_bigquery_module() -> Any:
    """Lazily import and return ``google.cloud.bigquery`` (thread-safe)."""
    global _BQ_MODULE
    if _BQ_MODULE is not None:
        return _BQ_MODULE
    with _BQ_MODULE_LOCK:
        if _BQ_MODULE is None:
            configure_bigquery_env()
            with warnings.catch_warnings():
                warnings.filterwarnings("ignore", category=UserWarning, module="google.auth._default")
                from google.cloud import bigquery as _real_bigquery

            _BQ_MODULE = _real_bigquery
        return _BQ_MODULE


class LazyBigQueryModule:
    """Attribute proxy that defers importing ``google.cloud.bigquery`` until accessed.

    Supports ``unittest.mock.patch("<module>.bigquery.Client", ...)`` cleanly because
    ``setattr`` places the mock on the proxy's ``__dict__``, overriding ``__getattr__``
    for the duration of the patch.
    """

    def __getattr__(self, name: str) -> Any:
        return getattr(get_bigquery_module(), name)

    def __repr__(self) -> str:
        return "<LazyBigQueryModule 'google.cloud.bigquery'>"


def _is_exception_subclass(exc: BaseException, module_name: str, attr_name: str) -> bool:
    """Check ``isinstance(exc, module.attr)`` without triggering any new module imports."""
    mod = sys.modules.get(module_name)
    if mod is None:
        return False
    cls = getattr(mod, attr_name, None)
    return isinstance(cls, type) and isinstance(exc, cls)


def is_forbidden_error(exc: BaseException) -> bool:
    return _is_exception_subclass(exc, "google.api_core.exceptions", "Forbidden")


def is_unauthorized_error(exc: BaseException) -> bool:
    return _is_exception_subclass(
        exc, "google.api_core.exceptions", "Unauthorized"
    ) or _is_exception_subclass(exc, "google.auth.exceptions", "GoogleAuthError")


def is_not_found_error(exc: BaseException) -> bool:
    return _is_exception_subclass(exc, "google.api_core.exceptions", "NotFound")


def is_fatal_preview_error(exc: BaseException) -> bool:
    return is_forbidden_error(exc) or is_unauthorized_error(exc) or is_not_found_error(exc)


def is_permission_or_auth_error(exc: BaseException) -> bool:
    """Return True if ``exc`` represents a 403 permission error or 401/credential failure."""
    if is_forbidden_error(exc) or is_unauthorized_error(exc):
        return True
    msg_lower = str(exc).lower()
    return any(
        tok in msg_lower
        for tok in (
            "403",
            "401",
            "bigquery.jobs.create",
            "access denied",
            "reauthentication",
            "invalid_grant",
            "invalid_rapt",
        )
    )


def _classify_auth_error_state(exc: BaseException) -> str:
    """Classify an auth/permission exception as ``'denied'`` (403) or ``'auth_error'`` (401)."""
    if is_forbidden_error(exc):
        return "denied"
    msg_lower = str(exc).lower()
    if any(tok in msg_lower for tok in ("403", "bigquery.jobs.create", "access denied", "permission")):
        return "denied"
    return "auth_error"


class BigQueryClientManager:
    """Thread-safe pool managing shared ADC credentials and Keep-Alive BigQuery clients."""

    def __init__(self) -> None:
        self._state_lock = threading.RLock()
        self._cred_lock = threading.Lock()
        self._clients: Dict[str, Any] = {}
        self._inflight_locks: Dict[str, threading.Lock] = {}
        self._credentials: Optional[Any] = None
        self._default_project: Optional[str] = None
        self._invalidation_callbacks: List[Callable[[], None]] = []
        self._status: BigQueryConnectionStatus = BigQueryConnectionStatus()
        self._status_listeners: List[Callable[[BigQueryConnectionStatus], None]] = []
        self._warmup_thread: Optional[threading.Thread] = None
        self._reconnect_thread: Optional[threading.Thread] = None

    def get_connection_status(self) -> BigQueryConnectionStatus:
        """Return the latest BigQuery connection status snapshot."""
        with self._state_lock:
            return self._status

    def register_status_listener(self, callback: Callable[[BigQueryConnectionStatus], None]) -> None:
        """Register a listener invoked whenever connection status changes."""
        if not callable(callback):
            return
        with self._state_lock:
            if callback not in self._status_listeners:
                self._status_listeners.append(callback)

    def unregister_status_listener(self, callback: Callable[[BigQueryConnectionStatus], None]) -> None:
        """Remove a previously registered status listener."""
        with self._state_lock:
            if callback in self._status_listeners:
                self._status_listeners.remove(callback)

    def _emit_status(
        self,
        state: str,
        project_id: Optional[str] = None,
        message: str = "",
        detail: str = "",
    ) -> BigQueryConnectionStatus:
        status = BigQueryConnectionStatus(
            state=state,
            project_id=project_id,
            message=message,
            detail=detail,
        )
        with self._state_lock:
            self._status = status
            listeners = list(self._status_listeners)
        for listener in listeners:
            try:
                listener(status)
            except Exception as exc:
                logger.debug(f"BigQuery status listener callback failed: {exc}")
        return status

    def register_invalidation_callback(self, callback: Callable[[], None]) -> None:
        """Register a hook invoked whenever cached credentials/clients are invalidated."""
        if not callable(callback):
            return
        with self._state_lock:
            if callback not in self._invalidation_callbacks:
                self._invalidation_callbacks.append(callback)

    def _get_inflight_lock(self, key: str) -> threading.Lock:
        with self._state_lock:
            lock = self._inflight_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._inflight_locks[key] = lock
            return lock

    def _try_get_shared_credentials(self, bq_mod: Any) -> Tuple[Optional[Any], Optional[str]]:
        if self._credentials is not None:
            return self._credentials, self._default_project
        with self._cred_lock:
            if self._credentials is not None:
                return self._credentials, self._default_project
            try:
                with warnings.catch_warnings():
                    warnings.filterwarnings("ignore", category=UserWarning, module="google.auth._default")
                    import google.auth

                    scopes = getattr(getattr(bq_mod, "Client", None), "SCOPE", None)
                    creds, default_proj = google.auth.default(scopes=scopes)
                self._credentials = creds
                self._default_project = default_proj
                return creds, default_proj
            except Exception as exc:
                logger.debug(f"Shared google.auth.default() lookup skipped/deferred: {exc}")
                return None, None

    @staticmethod
    def _configure_keep_alive(client: Any) -> None:
        """Mount pooled Keep-Alive HTTPS adapter onto client's transport session."""
        session = getattr(client, "_http", None)
        if session is None or not hasattr(session, "mount"):
            return
        try:
            from requests.adapters import HTTPAdapter

            adapter = HTTPAdapter(pool_connections=8, pool_maxsize=16)
            session.mount("https://", adapter)
        except Exception as exc:
            logger.debug(f"Could not configure HTTPS Keep-Alive pool on BigQuery client: {exc}")

    @staticmethod
    def _close_client_quietly(client: Any) -> None:
        if client is None:
            return
        try:
            if hasattr(client, "close") and callable(client.close):
                client.close()
        except Exception as exc:
            logger.debug(f"Error closing cached BigQuery client: {exc}")

    def get_client(
        self,
        project_id: Optional[str] = None,
        client_factory: Optional[Callable[..., Any]] = None,
    ) -> Any:
        """Return a pooled ``bigquery.Client`` for ``project_id`` (or call patched mock factory)."""
        configure_bigquery_env()
        explicit_project = str(project_id or "").strip()
        bq_mod = get_bigquery_module()
        real_client_cls = getattr(bq_mod, "Client", None)

        # Preserve unittest.mock.patch() compatibility without polluting the production pool.
        if client_factory is not None and client_factory is not real_client_cls:
            return client_factory(project=explicit_project) if explicit_project else client_factory()

        norm_project = explicit_project or str(os.environ.get("GOOGLE_CLOUD_PROJECT", "")).strip()

        with self._state_lock:
            cached = self._clients.get(norm_project)
            if cached is not None:
                return cached

        init_lock = self._get_inflight_lock(norm_project)
        with init_lock:
            with self._state_lock:
                cached = self._clients.get(norm_project)
                if cached is not None:
                    return cached

            creds, default_proj = self._try_get_shared_credentials(bq_mod)
            effective_project = norm_project or str(default_proj or "").strip() or None

            kwargs: Dict[str, Any] = {}
            if effective_project:
                kwargs["project"] = effective_project
            if creds is not None:
                kwargs["credentials"] = creds

            client = bq_mod.Client(**kwargs)
            self._configure_keep_alive(client)

            client_project = getattr(client, "project", None)
            client_proj_str = client_project.strip() if isinstance(client_project, str) else ""

            with self._state_lock:
                self._clients[norm_project] = client
                if client_proj_str:
                    self._clients.setdefault(client_proj_str, client)
            return client

    def invalidate_all(self) -> None:
        """Clear cached credentials and pooled clients (e.g. after re-login or 401)."""
        with self._state_lock:
            clients_snapshot = list(self._clients.values())
            self._clients.clear()
            callbacks = list(self._invalidation_callbacks)

        with self._cred_lock:
            self._credentials = None
            self._default_project = None

        seen_ids: Set[int] = set()
        for client in clients_snapshot:
            cid = id(client)
            if cid in seen_ids:
                continue
            seen_ids.add(cid)
            self._close_client_quietly(client)

        for cb in callbacks:
            try:
                cb()
            except Exception as exc:
                logger.debug(f"Client invalidation callback failed: {exc}")

    def invalidate_on_auth_error(self, exc: BaseException) -> bool:
        """Invalidate cached credentials/clients if ``exc`` represents an auth or permission failure."""
        if is_permission_or_auth_error(exc) or "credentials" in str(exc).lower():
            self.invalidate_all()
            return True
        return False

    def _reset_http_pool(self, client: Any) -> None:
        """Close idle HTTP adapters on ``client`` and re-mount Keep-Alive adapter."""
        session = getattr(client, "_http", None)
        if session is not None:
            adapters = getattr(session, "adapters", None)
            if isinstance(adapters, dict):
                for adapter in list(adapters.values()):
                    try:
                        if hasattr(adapter, "close") and callable(adapter.close):
                            adapter.close()
                    except Exception:
                        pass
        self._configure_keep_alive(client)

    def refresh_credentials_fast(
        self,
        project_id: Optional[str] = None,
        client: Optional[Any] = None,
    ) -> Any:
        """Refresh the OAuth2 access token in-place (~1-2s) and reset HTTP sockets on ``client``.

        Falls back to full client invalidation and recreation if in-place refresh is
        unsupported or fails.
        """
        explicit_project = str(project_id or "").strip()
        norm_project = explicit_project or str(os.environ.get("GOOGLE_CLOUD_PROJECT", "")).strip()

        target_client = client
        if target_client is None:
            with self._state_lock:
                target_client = self._clients.get(norm_project)

        creds = None
        if target_client is not None:
            creds = getattr(target_client, "_credentials", None) or getattr(target_client, "credentials", None)
        if creds is None:
            with self._cred_lock:
                creds = self._credentials

        if target_client is not None and creds is not None and callable(getattr(creds, "refresh", None)):
            try:
                with self._cred_lock:
                    from google.auth.transport.requests import Request

                    creds.refresh(Request())
                self._reset_http_pool(target_client)
                return target_client
            except Exception as exc:
                logger.debug(f"In-place OAuth token refresh failed, rebuilding pooled client: {exc}")

        self.invalidate_all()
        return self.get_client(project_id=project_id)

    def run_with_auth_retry(
        self,
        project_id: Optional[str],
        operation: Callable[[Any], Any],
        *,
        explicit_client: Optional[Any] = None,
        client_factory: Optional[Callable[..., Any]] = None,
    ) -> Any:
        """Execute ``operation(client)`` with fast token refresh + 1 silent retry on 403/401.

        Respects injected ``explicit_client`` instances and mocked ``client_factory``
        callables by executing ``operation`` once without retry or pool mutation.
        """
        if explicit_client is not None:
            return operation(explicit_client)

        bq_mod = get_bigquery_module()
        real_client_cls = getattr(bq_mod, "Client", None)
        if client_factory is not None and client_factory is not real_client_cls:
            mock_client = self.get_client(project_id=project_id, client_factory=client_factory)
            return operation(mock_client)

        client = self.get_client(project_id=project_id, client_factory=client_factory)
        raw_proj = getattr(client, "project", None)
        active_proj = str(project_id or (raw_proj if isinstance(raw_proj, str) else "") or "").strip() or None

        try:
            res = operation(client)
            cur_status = self.get_connection_status()
            if cur_status.state != "ready" or cur_status.project_id != active_proj:
                msg = f"BigQuery ready ({active_proj})" if active_proj else "BigQuery ready"
                detail = (
                    f"Verified access on '{active_proj}'."
                    if active_proj
                    else "BigQuery operation succeeded."
                )
                self._emit_status("ready", active_proj, msg, detail)
            return res
        except Exception as exc:
            if not is_permission_or_auth_error(exc):
                raise

            logger.info(
                f"BigQuery returned auth/permission error ({exc}); refreshing OAuth token and retrying once..."
            )
            try:
                refreshed_client = self.refresh_credentials_fast(project_id=project_id, client=client)
            except Exception as refresh_exc:
                err_state = _classify_auth_error_state(exc)
                self._emit_status(
                    err_state,
                    active_proj,
                    f"BigQuery access denied ({active_proj})"
                    if err_state == "denied"
                    else "BigQuery authentication required",
                    str(refresh_exc),
                )
                self.invalidate_all()
                raise exc from refresh_exc

            try:
                res = operation(refreshed_client)
                msg = f"BigQuery ready ({active_proj})" if active_proj else "BigQuery ready"
                detail = (
                    f"Verified access on '{active_proj}'."
                    if active_proj
                    else "BigQuery operation succeeded."
                )
                self._emit_status("ready", active_proj, msg, detail)
                return res
            except Exception as retry_exc:
                if is_permission_or_auth_error(retry_exc):
                    err_state = _classify_auth_error_state(retry_exc)
                    if err_state == "denied":
                        msg = (
                            f"BigQuery access denied ({active_proj})"
                            if active_proj
                            else "BigQuery access denied"
                        )
                        detail = (
                            f"Missing permission on '{active_proj}'. Enable access in Idira, then click Reset BigQuery Session."
                            if active_proj
                            else "Missing BigQuery permission. Enable access in Idira, then click Reset BigQuery Session."
                        )
                    else:
                        msg = "BigQuery authentication required"
                        detail = "Credentials expired or invalid. Run gcloud auth login or click Reset BigQuery Session."
                    self._emit_status(err_state, active_proj, msg, detail)
                    self.invalidate_all()
                raise

    def verify_job_create_access(
        self,
        project_id: Optional[str] = None,
        *,
        force_refresh: bool = False,
        timeout: float = 15.0,
    ) -> BigQueryConnectionStatus:
        """Check ``bigquery.jobs.create`` permission via a zero-byte ``SELECT 1`` dry-run."""
        configure_bigquery_env()
        target_project = str(
            project_id or os.environ.get("GOOGLE_CLOUD_PROJECT", "") or self._default_project or ""
        ).strip()
        self._emit_status(
            "checking",
            target_project or None,
            "Checking BigQuery access...",
            f"Verifying bigquery.jobs.create on '{target_project}'..." if target_project else "",
        )

        try:
            if force_refresh:
                with self._state_lock:
                    existing_client = self._clients.get(target_project)
                if existing_client is not None:
                    client = self.refresh_credentials_fast(
                        project_id=target_project or None,
                        client=existing_client,
                    )
                else:
                    self.invalidate_all()
                    client = self.get_client(project_id=target_project or None)
            else:
                client = self.get_client(project_id=target_project or None)
        except Exception as exc:
            err_state = _classify_auth_error_state(exc) if is_permission_or_auth_error(exc) else "error"
            self.invalidate_all()
            return self._emit_status(
                err_state,
                target_project or None,
                "BigQuery authentication required" if err_state == "auth_error" else "BigQuery connection error",
                str(exc),
            )

        raw_proj = getattr(client, "project", None)
        active_project = target_project or (raw_proj.strip() if isinstance(raw_proj, str) else "")
        if not active_project:
            return self._emit_status(
                "unconfigured",
                None,
                "No BigQuery project configured",
                "Configure Workbench Dataset in Settings to verify BigQuery access.",
            )

        bq_mod = get_bigquery_module()
        if not hasattr(client, "query") or not hasattr(bq_mod, "QueryJobConfig"):
            return self._emit_status(
                "idle",
                active_project,
                f"BigQuery client initialized ({active_project})",
                "Dry-run probe skipped (non-standard client).",
            )

        try:
            job_config = bq_mod.QueryJobConfig(dry_run=True, use_query_cache=False)
            client.query(
                "SELECT 1",
                job_config=job_config,
                project=active_project,
                job_retry=None,
                timeout=timeout,
            )
            return self._emit_status(
                "ready",
                active_project,
                f"BigQuery ready ({active_project})",
                f"Verified bigquery.jobs.create permission on '{active_project}'.",
            )
        except Exception as exc:
            err_state = _classify_auth_error_state(exc) if is_permission_or_auth_error(exc) else "error"
            if err_state == "auth_error" or force_refresh:
                self.invalidate_all()
            if err_state == "denied":
                msg = f"BigQuery access denied ({active_project})"
                detail = f"Missing bigquery.jobs.create on '{active_project}'. Enable access in Idira, then click Reconnect."
            elif err_state == "auth_error":
                msg = "BigQuery authentication required"
                detail = "Credentials expired or missing. Run gcloud auth login (🔑) or click Reconnect."
            else:
                msg = f"BigQuery check failed ({active_project})"
                detail = str(exc)
            return self._emit_status(err_state, active_project, msg, detail)

    def reconnect_async(
        self,
        project_id: Optional[str] = None,
        force_refresh: bool = True,
        on_complete: Optional[Callable[[BigQueryConnectionStatus], None]] = None,
    ) -> threading.Thread:
        """Refresh BigQuery session and verify ``bigquery.jobs.create`` in a background thread."""
        configure_bigquery_env()
        target_project = str(
            project_id or os.environ.get("GOOGLE_CLOUD_PROJECT", "") or self._default_project or ""
        ).strip() or None

        with self._state_lock:
            if self._reconnect_thread is not None and self._reconnect_thread.is_alive():
                return self._reconnect_thread

            def _reconnect() -> None:
                status = self.verify_job_create_access(project_id=target_project, force_refresh=force_refresh)
                if callable(on_complete):
                    try:
                        on_complete(status)
                    except Exception as exc:
                        logger.debug(f"reconnect_async callback error: {exc}")

            th = threading.Thread(target=_reconnect, daemon=True, name="BigQueryReconnect")
            self._reconnect_thread = th
            th.start()
            return th

    def prewarm_async(
        self,
        project_id: Optional[str] = None,
        include_pandas: bool = True,
        verify_access: bool = True,
    ) -> threading.Thread:
        """Pre-import heavy SDK/DataFrame libraries, initialize client, and verify access."""
        configure_bigquery_env()
        target_project = str(project_id or os.environ.get("GOOGLE_CLOUD_PROJECT", "")).strip() or None

        with self._state_lock:
            if self._warmup_thread is not None and self._warmup_thread.is_alive():
                return self._warmup_thread

            def _warm() -> None:
                try:
                    get_bigquery_module()
                    if include_pandas:
                        import pandas  # noqa: F401
                    if target_project:
                        self.get_client(target_project)
                        if verify_access:
                            self.verify_job_create_access(project_id=target_project, force_refresh=False)
                except Exception as exc:
                    logger.debug(f"Background BigQuery warmup skipped/incomplete: {exc}")

            th = threading.Thread(target=_warm, daemon=True, name="BigQueryWarmup")
            self._warmup_thread = th
            th.start()
            return th

    def close_all(self) -> None:
        """Cleanly close all pooled BigQuery clients on application exit."""
        self.invalidate_all()


_DEFAULT_MANAGER: Optional[BigQueryClientManager] = None
_MANAGER_LOCK = threading.Lock()


def get_client_manager() -> BigQueryClientManager:
    """Return the process-wide ``BigQueryClientManager`` singleton."""
    global _DEFAULT_MANAGER
    if _DEFAULT_MANAGER is None:
        with _MANAGER_LOCK:
            if _DEFAULT_MANAGER is None:
                _DEFAULT_MANAGER = BigQueryClientManager()
    return _DEFAULT_MANAGER


def get_bigquery_client(
    project_id: Optional[str] = None,
    client_factory: Optional[Callable[..., Any]] = None,
) -> Any:
    """Return a cached/pooled BigQuery client for ``project_id``."""
    return get_client_manager().get_client(project_id=project_id, client_factory=client_factory)


def run_with_bigquery_auth_retry(
    project_id: Optional[str],
    operation: Callable[[Any], Any],
    *,
    explicit_client: Optional[Any] = None,
    client_factory: Optional[Callable[..., Any]] = None,
) -> Any:
    """Execute ``operation(client)`` with fast OAuth token refresh + 1 retry on 403/401."""
    return get_client_manager().run_with_auth_retry(
        project_id=project_id,
        operation=operation,
        explicit_client=explicit_client,
        client_factory=client_factory,
    )


def verify_bigquery_access(
    project_id: Optional[str] = None,
    *,
    force_refresh: bool = False,
    timeout: float = 15.0,
) -> BigQueryConnectionStatus:
    """Verify ``bigquery.jobs.create`` permission via a zero-byte dry-run probe."""
    return get_client_manager().verify_job_create_access(
        project_id=project_id,
        force_refresh=force_refresh,
        timeout=timeout,
    )


def reconnect_bigquery_async(
    project_id: Optional[str] = None,
    force_refresh: bool = True,
    on_complete: Optional[Callable[[BigQueryConnectionStatus], None]] = None,
) -> threading.Thread:
    """Refresh BigQuery session and verify access in a background thread."""
    return get_client_manager().reconnect_async(
        project_id=project_id,
        force_refresh=force_refresh,
        on_complete=on_complete,
    )


def get_bigquery_connection_status() -> BigQueryConnectionStatus:
    """Return the latest BigQuery connection status snapshot."""
    return get_client_manager().get_connection_status()


def register_connection_status_listener(callback: Callable[[BigQueryConnectionStatus], None]) -> None:
    """Register a listener invoked when BigQuery connection status changes."""
    get_client_manager().register_status_listener(callback)


def unregister_connection_status_listener(callback: Callable[[BigQueryConnectionStatus], None]) -> None:
    """Unregister a previously registered BigQuery connection status listener."""
    get_client_manager().unregister_status_listener(callback)


def invalidate_bigquery_clients() -> None:
    """Clear all pooled BigQuery clients and cached ADC credentials."""
    get_client_manager().invalidate_all()


def invalidate_on_auth_error(exc: BaseException) -> bool:
    """Invalidate pooled BigQuery state if ``exc`` is an authentication/token error."""
    return get_client_manager().invalidate_on_auth_error(exc)


def prewarm_bigquery_async(
    project_id: Optional[str] = None,
    include_pandas: bool = True,
    verify_access: bool = True,
) -> threading.Thread:
    """Launch non-blocking background warmup of BigQuery SDK, pandas, and initial client."""
    return get_client_manager().prewarm_async(
        project_id=project_id,
        include_pandas=include_pandas,
        verify_access=verify_access,
    )


def close_bigquery_clients() -> None:
    """Close all pooled BigQuery clients cleanly."""
    if _DEFAULT_MANAGER is not None:
        _DEFAULT_MANAGER.close_all()


def register_invalidation_callback(callback: Callable[[], None]) -> None:
    """Register a callback to run whenever BigQuery client state is invalidated."""
    get_client_manager().register_invalidation_callback(callback)
