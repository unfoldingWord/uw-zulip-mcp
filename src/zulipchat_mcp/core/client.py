"""Zulip API client wrapper for MCP integration."""

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse, urlunparse

from zulip import Client

from ..config import ConfigManager
from .audit import log_channel_access, log_tool_invocation
from .cache import cache_decorator, stream_cache, user_cache
from .channel_filter import get_channel_filter, is_channel_allowed

if TYPE_CHECKING:
    from .request_credentials import AuthFailureSignal, RequestCredentials

logger = logging.getLogger(__name__)

# Zulip returns this error code (with HTTP 401) when an API key is invalid —
# e.g. the user rotated or revoked it on the Zulip side. See _looks_like_auth_failure.
_AUTH_FAILURE_CODES = {"UNAUTHORIZED"}


def _looks_like_auth_failure(result: Any) -> bool:
    """True when a Zulip response dict signals a rejected API key / identity.

    Zulip returns ``{"result": "error", "code": "UNAUTHORIZED", ...}`` with
    HTTP 401 for a bad key. The zulip library's non-JSON fallback instead
    yields ``{"result": "http-error", "status_code": ...}``; cover that too.
    """
    if not isinstance(result, dict):
        return False
    code = result.get("code")
    if isinstance(code, str) and code.upper() in _AUTH_FAILURE_CODES:
        return True
    if result.get("result") == "http-error" and result.get("status_code") in (401, 403):
        return True
    return False


def _install_auth_failure_hook(client: Client, signal: "AuthFailureSignal") -> None:
    """Wrap ``do_api_query`` so every API response is checked for an auth failure.

    ``do_api_query`` is the single chokepoint all Zulip API traffic funnels
    through, so one wrapper covers every endpoint. The instance attribute
    shadows the class method; internal ``self.do_api_query`` calls resolve to it.
    """
    original = client.do_api_query

    def wrapped(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = original(*args, **kwargs)
        try:
            if _looks_like_auth_failure(result):
                signal.trip()
        except Exception:  # never let detection break a real API call
            pass
        return result

    client.do_api_query = wrapped  # type: ignore[method-assign]


# (connect, read) timeout in seconds for the direct file-upload fallback.
UPLOAD_TIMEOUT_SECONDS = (10, 120)


@dataclass
class ZulipMessage:
    """Represents a Zulip message."""

    id: int
    sender_full_name: str
    sender_email: str
    timestamp: int
    content: str
    type: str
    stream_name: str = ""
    subject: str = ""


@dataclass
class ZulipStream:
    """Represents a Zulip stream."""

    id: int
    name: str
    description: str
    invite_only: bool = False


@dataclass
class ZulipUser:
    """Represents a Zulip user."""

    id: int
    full_name: str
    email: str
    is_active: bool = True


class ZulipClientWrapper:
    """Wrapper around Zulip client with enhanced functionality and dual identity support."""

    def __init__(
        self,
        config_manager: ConfigManager | None = None,
        use_bot_identity: bool = False,
        *,
        credentials: "RequestCredentials | None" = None,
        site: str | None = None,
    ):
        """Initialize Zulip client wrapper.

        Args:
            config_manager: Configuration manager instance
            use_bot_identity: If True, use bot credentials when available
            credentials: Explicit per-request user credentials (hosted mode).
                When provided, config_manager credential lookup is bypassed
                and `site` must be supplied (always the server-pinned site).
            site: Zulip site URL to pair with explicit credentials.
        """
        # Per-request user clients (hosted mode) watch for a rotated/revoked key
        # so the middleware can clear it and prompt re-enrollment. Captured here,
        # in the request context, because _create_client may run in a worker
        # thread where the contextvar is no longer reachable.
        self._auth_signal: AuthFailureSignal | None = None

        if credentials is not None:
            if not site:
                raise ValueError("site is required with explicit credentials")
            from .request_credentials import get_auth_failure_signal

            self.config_manager = config_manager
            self.use_bot_identity = False
            self._client_config = {
                "email": credentials.email,
                "api_key": credentials.api_key,
                "site": site,
                "config_file": None,
            }
            self.identity = "user"
            self.identity_name = credentials.email.split("@")[0]
            self._client: Client | None = None
            self.current_email: str | None = credentials.email
            self._base_url = self._normalize_site_base_url(site)
            self._auth_signal = get_auth_failure_signal()
            return

        cm = config_manager or ConfigManager()
        self.config_manager = cm
        self.use_bot_identity = use_bot_identity

        # Check if bot identity is requested and available. Bot identity
        # only needs bot credentials — user credentials may be absent
        # (hosted mode configures the bot server-side and nothing else).
        if use_bot_identity and cm.has_bot_credentials():
            self._client_config = cm.get_zulip_client_config(use_bot=True)
            self.identity = "bot"
            self.identity_name = cm.config.bot_name or "Bot"
        else:
            if not cm.validate_config():
                raise ValueError("Invalid Zulip configuration")
            self._client_config = cm.get_zulip_client_config(use_bot=False)
            self.identity = "user"
            email = self._client_config.get("email")
            self.identity_name = email.split("@")[0] if email else "User"

        # Lazy loading: client created on first API call
        self._client = None
        self.current_email = self._client_config.get("email")
        site = self._client_config.get("site")
        self._base_url = self._normalize_site_base_url(site) if site else ""

    @staticmethod
    def _normalize_site_base_url(base_url: str) -> str:
        """Normalize a site URL so it points to the realm root, not API endpoints."""
        parsed = urlparse(base_url.strip())
        path = parsed.path.rstrip("/")
        if path.endswith("/api"):
            path = path[: -len("/api")]
        elif path.startswith("/api/v") and path[6:].isdigit():
            path = ""
        elif "/api/v" in path:
            path_prefix, _, version_suffix = path.rpartition("/api/v")
            if version_suffix.isdigit():
                path = path_prefix

        if parsed.scheme and parsed.netloc:
            return urlunparse((parsed.scheme, parsed.netloc, path, "", "", ""))

        return path or parsed.netloc or base_url.strip().rstrip("/")

    @property
    def client(self) -> Client:
        """Lazy-loaded Zulip client. Creates connection on first access."""
        if self._client is None:
            self._client = self._create_client()
        return self._client

    def _create_client(self) -> Client:
        """Create and configure the Zulip client."""
        try:
            if self._client_config.get("config_file"):
                client = Client(config_file=self._client_config["config_file"])
                # Backfill properties from loaded client config
                if not self.current_email and hasattr(client, "email"):
                    self.current_email = client.email
                    # Update identity name if it was default "User"/Bot
                    if self.identity_name in ("User", "Bot") and self.current_email:
                        self.identity_name = self.current_email.split("@")[0]

                if not self._base_url and hasattr(client, "base_url"):
                    self._base_url = self._normalize_site_base_url(client.base_url)
            else:
                client = Client(
                    email=self._client_config["email"],
                    api_key=self._client_config["api_key"],
                    site=self._client_config["site"],
                )
        except Exception as e:
            raise ConnectionError(f"Failed to connect to Zulip: {e}") from e

        if self._auth_signal is not None:
            _install_auth_failure_hook(client, self._auth_signal)
        return client

    @property
    def is_connected(self) -> bool:
        """Check if client connection has been established."""
        return self._client is not None

    @property
    def base_url(self) -> str:
        """Get the base URL for API calls. Ensures client is initialized to load config."""
        if not self._base_url and self._client is None:
            _ = self.client
        return self._base_url

    def send_message(
        self,
        message_type: str,
        to: str | list[str],
        content: str,
        topic: str | None = None,
    ) -> dict[str, Any]:
        """Send a message to a stream or user."""
        # Channel filter: block writes to excluded channels (checks name + privacy)
        if message_type == "stream":
            stream_name = to if isinstance(to, str) else to[0]
            cf = get_channel_filter()
            if not cf.is_channel_allowed_with_privacy(stream_name):
                from .channel_filter import _increment_blocked

                _increment_blocked("send")
                logger.warning(
                    "Blocked send to '%s': channel excluded by policy", stream_name
                )
                log_tool_invocation(
                    "send_message",
                    stream=stream_name,
                    identity=self.identity,
                    blocked=True,
                    reason="channel_filter",
                )
                return {
                    "result": "error",
                    "msg": f"Channel '{stream_name}' is outside the configured channel filter scope",
                }

        # Channel filter: block DMs if configured
        if message_type == "private":
            cf = get_channel_filter()
            if cf.config.enabled and cf.config.exclude_dms:
                log_tool_invocation(
                    "send_message",
                    identity=self.identity,
                    blocked=True,
                    reason="dms_excluded",
                )
                return {
                    "result": "error",
                    "msg": "Direct messages are disabled by channel filter configuration",
                }

        request: dict[str, Any] = {"type": message_type, "content": content}

        if message_type == "stream":
            stream_name = to if isinstance(to, str) else to[0]
            request["to"] = stream_name
            if topic:
                request["topic"] = topic
            log_channel_access(stream_name, "send", identity=self.identity)
        else:  # private message
            request["to"] = to if isinstance(to, list) else [to]

        return self.client.send_message(request)

    def get_messages_raw(
        self,
        anchor: str = "newest",
        num_before: int = 100,
        num_after: int = 0,
        narrow: list[dict[str, Any]] | None = None,
        include_anchor: bool = True,
        client_gravatar: bool = True,
        apply_markdown: bool = True,
        anchor_date: str | None = None,
    ) -> dict[str, Any]:
        """Get raw messages response from Zulip API.

        Args:
            anchor: Message ID or special value ("newest", "oldest", "first_unread", "date")
            anchor_date: ISO 8601 datetime string, required when anchor="date" (Zulip 12.0+)
            num_before: Number of messages before anchor to fetch
            num_after: Number of messages after anchor to fetch
            narrow: List of narrow filter dicts
            include_anchor: Whether to include the anchor message
            client_gravatar: Use client-side gravatar
            apply_markdown: Render markdown in content
        """
        request: dict[str, Any] = {
            "anchor": anchor,
            "num_before": num_before,
            "num_after": num_after,
            "narrow": narrow or [],
            "include_anchor": include_anchor,
            "client_gravatar": client_gravatar,
            "apply_markdown": apply_markdown,
        }

        # Add anchor_date for time-based queries (Zulip 12.0+, feature level 445)
        if anchor == "date" and anchor_date:
            request["anchor_date"] = anchor_date

        response = self.client.get_messages(request)

        # Channel filter: remove messages from excluded channels/DMs
        if response.get("result") == "success" and "messages" in response:
            response["messages"] = get_channel_filter().filter_messages(
                response["messages"]
            )

        return response

    def get_messages(
        self,
        anchor: str = "newest",
        num_before: int = 50,
        num_after: int = 0,
        narrow: list[dict[str, str]] | None = None,
    ) -> list[ZulipMessage]:
        """Convenience method returning typed ZulipMessage objects.

        This wraps get_messages_raw and maps results to ZulipMessage dataclass
        instances for internal tooling that expects object-style access.
        """
        raw = self.get_messages_raw(
            anchor=anchor,
            num_before=num_before,
            num_after=num_after,
            narrow=narrow,
            include_anchor=True,
            client_gravatar=True,
            apply_markdown=True,
        )
        messages: list[ZulipMessage] = []
        for m in raw.get("messages", []):
            try:
                messages.append(
                    ZulipMessage(
                        id=int(m.get("id", 0)),
                        sender_full_name=m.get("sender_full_name", ""),
                        sender_email=m.get("sender_email", ""),
                        timestamp=int(m.get("timestamp", 0)),
                        content=m.get("content", ""),
                        type=m.get("type", "stream"),
                        stream_name=m.get("display_recipient", ""),
                        subject=m.get("subject", ""),
                    )
                )
            except Exception:
                continue
        return messages

    @cache_decorator(ttl=300, key_prefix="messages_")
    def get_messages_from_stream(
        self,
        stream_name: str | None = None,
        topic: str | None = None,
        hours_back: int = 24,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Get messages from a specific stream within time range.

        Uses Zulip's anchor="date" + anchor_date parameter (Zulip 12.0+, feature level 445)
        to position the anchor at the cutoff time, then fetches messages after that point.
        """
        # Channel filter: block reads from excluded channels
        if stream_name and not is_channel_allowed(stream_name):
            log_tool_invocation(
                "get_messages_from_stream",
                stream=stream_name,
                identity=self.identity,
                blocked=True,
                reason="channel_filter",
            )
            return {
                "result": "success",
                "messages": [],
                "msg": f"Channel '{stream_name}' is outside the configured channel filter scope",
            }

        if stream_name:
            log_channel_access(stream_name, "read", identity=self.identity)

        narrow: list[dict[str, Any]] = []
        if stream_name:
            narrow.append({"operator": "stream", "operand": stream_name})
        if topic:
            narrow.append({"operator": "topic", "operand": topic})

        # Calculate cutoff time for time-based filtering
        cutoff_time = datetime.now() - timedelta(hours=hours_back)
        anchor_date_str = cutoff_time.strftime("%Y-%m-%dT%H:%M:%SZ")

        return self.get_messages_raw(
            anchor="date",
            anchor_date=anchor_date_str,
            narrow=narrow,
            num_before=0,  # No messages before the cutoff
            num_after=limit,  # Messages after the cutoff
            include_anchor=True,
            client_gravatar=True,
            apply_markdown=True,
        )

    def search_messages(self, query: str, num_results: int = 50) -> dict[str, Any]:
        """Search messages by content."""
        log_tool_invocation("search_messages", query=query, identity=self.identity)
        narrow = [{"operator": "search", "operand": query}]
        try:
            return self.get_messages_raw(
                narrow=narrow,
                num_before=num_results,
                include_anchor=True,
                client_gravatar=True,
                apply_markdown=True,
            )
        except Exception:
            # Fallback: try without narrow if search fails
            return self.get_messages_raw(
                num_before=num_results,
                include_anchor=True,
                client_gravatar=True,
                apply_markdown=True,
            )

    def get_streams(
        self,
        include_subscribed: bool = True,
        force_fresh: bool = False,
        include_public: bool | None = None,
        include_all_active: bool | None = None,
    ) -> dict[str, Any]:
        """Get list of streams."""
        if not force_fresh and include_public is None and include_all_active is None:
            # Check cache first
            cached_streams = stream_cache.get_streams()
            if cached_streams is not None:
                # Update index from cache (for ID-based lookups) then filter
                cf = get_channel_filter()
                cf.update_stream_index(cached_streams)
                filtered = cf.filter_streams(cached_streams)
                return {"result": "success", "streams": filtered}

        # Fetch from API
        kwargs: dict[str, Any] = {"include_subscribed": include_subscribed}
        if include_public is not None:
            kwargs["include_public"] = include_public
        if include_all_active is not None:
            kwargs["include_all_active"] = include_all_active

        response = self.client.get_streams(**kwargs)
        if response["result"] == "success":
            stream_cache.set_streams(response["streams"])

        # Channel filter: update stream metadata index BEFORE filtering
        # so ID-based lookups work for all streams (including blocked ones)
        if response.get("result") == "success" and "streams" in response:
            cf = get_channel_filter()
            cf.update_stream_index(response["streams"])
            response["streams"] = cf.filter_streams(response["streams"])

        return response

    def get_users(
        self,
        *,
        client_gravatar: bool = True,
        include_custom_profile_fields: bool = False,
    ) -> dict[str, Any]:
        """Get list of users.

        The default projection (gravatar on, no custom profile fields) is cached
        and shared for name resolution. A non-default projection is fetched fresh
        and is not cached, so it never pollutes the shared user cache.
        """
        use_defaults = client_gravatar and not include_custom_profile_fields
        if use_defaults:
            cached_users = user_cache.get_users()
            if cached_users is not None:
                return {"result": "success", "members": cached_users}
            response = self.client.get_users()
            if response.get("result") == "success":
                user_cache.set_users(response["members"])
            return response

        return self.client.get_members(
            request={
                "client_gravatar": client_gravatar,
                "include_custom_profile_fields": include_custom_profile_fields,
            }
        )

    def get_stream_topics(self, stream_id: int) -> dict[str, Any]:
        """Get recent topics for a stream."""
        # Channel filter: block by stream ID
        cf = get_channel_filter()
        if not cf.is_stream_id_allowed(stream_id):
            log_tool_invocation(
                "get_stream_topics",
                identity=self.identity,
                blocked=True,
                reason="stream_id_filter",
                extra={"stream_id": str(stream_id)},
            )
            return {
                "result": "error",
                "msg": f"Stream {stream_id} is outside the configured channel filter scope",
            }
        # Resolve name for audit log
        meta = cf._stream_index.get(stream_id)
        if meta:
            log_channel_access(meta["name"], "list_topics", identity=self.identity)
        return self.client.get_stream_topics(stream_id)

    def add_reaction(self, message_id: int, emoji_name: str) -> dict[str, Any]:
        """Add reaction to a message."""
        return self.client.add_reaction(
            {"message_id": message_id, "emoji_name": emoji_name}
        )

    def remove_reaction(self, message_id: int, emoji_name: str) -> dict[str, Any]:
        """Remove reaction from a message."""
        return self.client.remove_reaction(
            {"message_id": message_id, "emoji_name": emoji_name}
        )

    # Additional endpoints used by v0.4 tools
    def update_message(self, request: dict[str, Any]) -> dict[str, Any]:
        return self.client.update_message(request)

    def get_subscriptions(self) -> dict[str, Any]:
        return self.client.get_subscriptions()

    def update_subscription_settings(
        self, subscriptions: list[dict[str, Any]]
    ) -> dict[str, Any]:
        if hasattr(self.client, "update_subscription_settings"):
            return self.client.update_subscription_settings(
                subscription_data=subscriptions
            )
        return self.client.call_endpoint(
            "users/me/subscriptions/properties",
            method="PATCH",
            request={"subscription_data": subscriptions},
        )

    def add_subscriptions(
        self,
        subscriptions: Iterable[dict[str, Any]] | dict[str, Any] | None = None,
        *,
        streams: Iterable[dict[str, Any]] | dict[str, Any] | None = None,
        principals: list[str] | None = None,
        announce: bool | None = None,
        authorization_errors_fatal: bool | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Subscribe to streams or create-and-subscribe.

        Supports both "subscriptions=[...]" (preferred by tools) and
        "streams=[...]" (used by older client SDKs).
        """
        subs_input = subscriptions or streams or []
        if isinstance(subs_input, dict):
            subs_list = [subs_input]
        else:
            subs_list = list(subs_input)
        payload: dict[str, Any] = {"subscriptions": subs_list}
        if principals is not None:
            payload["principals"] = principals
        if announce is not None:
            payload["announce"] = announce
        if authorization_errors_fatal is not None:
            payload["authorization_errors_fatal"] = authorization_errors_fatal
        payload.update({k: v for k, v in kwargs.items() if v is not None})

        if hasattr(self.client, "add_subscriptions"):
            return self.client.add_subscriptions(
                streams=subs_list,
                **{k: v for k, v in payload.items() if k != "subscriptions"},
            )
        return self.client.call_endpoint(
            "users/me/subscriptions", method="POST", request=payload
        )

    def remove_subscriptions(
        self,
        subscriptions: Iterable[str],
        principals: Sequence[str] | Sequence[int] | None = None,
    ) -> dict[str, Any]:
        if hasattr(self.client, "remove_subscriptions"):
            return self.client.remove_subscriptions(
                streams=list(subscriptions), principals=principals
            )
        request: dict[str, Any] = {"subscriptions": list(subscriptions)}
        if principals is not None:
            request["principals"] = principals
        return self.client.call_endpoint(
            "users/me/subscriptions",
            method="DELETE",
            request=request,
        )

    def update_stream(self, stream_id: int, **updates: Any) -> dict[str, Any]:
        stream_data = {"stream_id": stream_id, **updates}
        if hasattr(self.client, "update_stream"):
            return self.client.update_stream(stream_data)
        return self.client.call_endpoint(
            f"streams/{stream_id}", method="PATCH", request=stream_data
        )

    def delete_stream(self, stream_id: int) -> dict[str, Any]:
        if hasattr(self.client, "delete_stream"):
            return self.client.delete_stream(stream_id)
        return self.client.call_endpoint(
            f"streams/{stream_id}", method="DELETE", request={}
        )

    def get_stream_id(self, stream: int | str) -> dict[str, Any]:
        if isinstance(stream, int):
            try:
                return self.client.call_endpoint(f"streams/{stream}")
            except Exception:
                return {"result": "error", "msg": "Failed to fetch stream info"}
        return self.client.get_stream_id(stream)

    def get_subscribers(self, stream_id: int) -> dict[str, Any]:
        """Get subscribers for a stream by ID.

        Note: SDK's get_subscribers expects stream name, not ID.
        We use call_endpoint directly with stream_id for efficiency.
        """
        # Channel filter: block by stream ID
        if not get_channel_filter().is_stream_id_allowed(stream_id):
            return {
                "result": "error",
                "msg": f"Stream {stream_id} is outside the configured channel filter scope",
            }
        return self.client.call_endpoint(
            f"streams/{stream_id}/members", method="GET", request={}
        )

    def mark_topic_as_read(self, stream_id: int, topic_name: str) -> dict[str, Any]:
        if hasattr(self.client, "mark_topic_as_read"):
            return self.client.mark_topic_as_read(
                stream_id=stream_id, topic_name=topic_name
            )
        return self.client.call_endpoint(
            "mark_topic_as_read",
            method="POST",
            request={"stream_id": stream_id, "topic_name": topic_name},
        )

    def mute_topic(self, stream_id: int, topic_name: str) -> dict[str, Any]:
        if hasattr(self.client, "mute_topic"):
            return self.client.mute_topic({"stream_id": stream_id, "topic": topic_name})
        return self.client.call_endpoint(
            "users/me/muted_topics",
            method="PATCH",
            request={"op": "add", "stream_id": stream_id, "topic": topic_name},
        )

    def unmute_topic(self, stream_id: int, topic_name: str) -> dict[str, Any]:
        if hasattr(self.client, "unmute_topic"):
            return self.client.unmute_topic(stream_id=stream_id, topic=topic_name)
        return self.client.call_endpoint(
            "users/me/muted_topics",
            method="PATCH",
            request={"op": "remove", "stream_id": stream_id, "topic": topic_name},
        )

    def delete_topic(self, stream_id: int, topic_name: str) -> dict[str, Any]:
        if hasattr(self.client, "delete_topic"):
            return self.client.delete_topic(stream_id=stream_id, topic_name=topic_name)
        # Fallback; Zulip may use POST for delete_topic
        try:
            return self.client.call_endpoint(
                f"streams/{stream_id}/delete_topic",
                method="POST",
                request={"topic_name": topic_name},
            )
        except Exception:
            return {"result": "error", "msg": "Failed to delete topic"}

    def edit_message(
        self,
        message_id: int,
        content: str | None = None,
        topic: str | None = None,
        propagate_mode: str = "change_one",
        send_notification_to_old_thread: bool = False,
        send_notification_to_new_thread: bool = True,
        stream_id: int | None = None,
    ) -> dict[str, Any]:
        """Edit a message."""
        request: dict[str, Any] = {"message_id": message_id}
        if content:
            request["content"] = content
        if topic:
            request["topic"] = topic
        if stream_id:
            request["stream_id"] = stream_id
        request["propagate_mode"] = propagate_mode
        request["send_notification_to_old_thread"] = send_notification_to_old_thread
        request["send_notification_to_new_thread"] = send_notification_to_new_thread

        return self.client.update_message(request)

    # -------------------------
    # Missing wrapper methods (v0.4 blockers)
    # -------------------------

    def get_user_by_email(
        self, email: str, include_custom_profile_fields: bool = False
    ) -> dict[str, Any]:
        """Fetch a single user by email."""
        if hasattr(self.client, "get_user_by_email"):
            try:
                return self.client.get_user_by_email(
                    email, include_custom_profile_fields=include_custom_profile_fields
                )
            except TypeError:
                return self.client.get_user_by_email(
                    {
                        "email": email,
                        "include_custom_profile_fields": include_custom_profile_fields,
                    }
                )
        return self.client.call_endpoint(
            f"users/{email}",
            method="GET",
            request={"include_custom_profile_fields": include_custom_profile_fields},
        )

    def get_user_by_id(
        self, user_id: int, include_custom_profile_fields: bool = False
    ) -> dict[str, Any]:
        """Fetch a single user by numeric ID."""
        if hasattr(self.client, "get_user_by_id"):
            return self.client.get_user_by_id(
                user_id, include_custom_profile_fields=include_custom_profile_fields
            )
        return self.client.call_endpoint(
            f"users/{user_id}",
            method="GET",
            request={"include_custom_profile_fields": include_custom_profile_fields},
        )

    def get_message(self, message_id: int) -> dict[str, Any]:
        """Fetch a single message by ID."""
        if hasattr(self.client, "get_message"):
            try:
                return self.client.get_message(message_id=message_id)
            except TypeError:
                return self.client.get_message({"message_id": message_id})
        return self.client.call_endpoint(
            f"messages/{message_id}", method="GET", request={}
        )

    def update_message_flags(
        self, messages: list[int], op: str, flag: str
    ) -> dict[str, Any]:
        """Add/remove a flag on a list of messages."""
        payload = {"messages": messages, "op": op, "flag": flag}
        if hasattr(self.client, "update_message_flags"):
            return self.client.update_message_flags(payload)
        return self.client.call_endpoint(
            "messages/flags", method="POST", request=payload
        )

    def register(self, **kwargs: Any) -> dict[str, Any]:
        """Register an event queue (events API)."""
        if hasattr(self.client, "register"):
            try:
                return self.client.register(**kwargs)
            except TypeError:
                return self.client.register(kwargs)
        return self.client.call_endpoint("register", method="POST", request=kwargs)

    def deregister(self, queue_id: str, timeout: float | None = None) -> dict[str, Any]:
        """Delete an event queue by ID."""
        if hasattr(self.client, "deregister"):
            return self.client.deregister(queue_id, timeout=timeout)
        return self.client.call_endpoint(
            "events", method="DELETE", request={"queue_id": queue_id}
        )

    def get_events(self, **kwargs: Any) -> dict[str, Any]:
        """Poll events from a queue (long-poll capable)."""
        if hasattr(self.client, "get_events"):
            return self.client.get_events(**kwargs)
        return self.client.call_endpoint("events", method="GET", request=kwargs)

    # Convenience methods referenced by users_v25
    def update_user(self, user_id: int, **updates: Any) -> dict[str, Any]:
        if hasattr(self.client, "update_user"):
            try:
                return self.client.update_user(user_id, **updates)
            except TypeError:
                return self.client.update_user({"user_id": user_id, **updates})
        return self.client.call_endpoint(
            f"users/{user_id}", method="PATCH", request=updates
        )

    def update_presence(
        self, status: str, ping_only: bool = False, new_user_input: bool = True
    ) -> dict[str, Any]:
        if hasattr(self.client, "update_presence"):
            return self.client.update_presence(
                {
                    "status": status,
                    "ping_only": ping_only,
                    "new_user_input": new_user_input,
                }
            )
        return self.client.call_endpoint(
            "users/me/presence",
            method="POST",
            request={
                "status": status,
                "ping_only": ping_only,
                "new_user_input": new_user_input,
            },
        )

    def upload_file(self, file_content: bytes, filename: str) -> dict[str, Any]:
        """Upload a file to Zulip.

        Args:
            file_content: The file content as bytes
            filename: The name of the file

        Returns:
            API response with upload details including 'uri' field
        """
        import io

        # The Zulip client expects a file-like object
        file_obj = io.BytesIO(file_content)
        file_obj.name = filename

        if hasattr(self.client, "upload_file"):
            return self.client.upload_file(file_obj)

        # Fallback to direct API call
        import requests

        url = f"{self.base_url}/api/v1/user_uploads"
        files = {"file": (filename, file_content)}

        # Use proper authentication format
        import base64

        auth_string = f"{self.client.email}:{self.client.api_key}"
        auth_bytes = base64.b64encode(auth_string.encode()).decode()
        headers = {"Authorization": f"Basic {auth_bytes}"}

        try:
            response = requests.post(
                url,
                files=files,
                headers=headers,
                timeout=UPLOAD_TIMEOUT_SECONDS,
            )
        except requests.Timeout:
            return {
                "result": "error",
                "msg": (
                    "Upload failed: the Zulip server did not respond in time "
                    f"(connect {UPLOAD_TIMEOUT_SECONDS[0]}s, "
                    f"read {UPLOAD_TIMEOUT_SECONDS[1]}s)."
                ),
            }
        if response.status_code == 200:
            return {"result": "success", **response.json()}
        # Never echo credentials back, even if a proxy reflects the request.
        body = response.text
        for secret in (auth_bytes, str(self.client.api_key)):
            if secret:
                body = body.replace(secret, "[REDACTED]")
        return {"result": "error", "msg": f"Upload failed: {body}"}

    def get_daily_summary(
        self, streams: list[str] | None = None, hours_back: int = 24
    ) -> dict[str, Any]:
        """Get daily message summary."""
        if not streams:
            # Get all subscribed streams
            streams_response = self.get_streams()
            if streams_response["result"] == "success":
                streams = [
                    s["name"]
                    for s in streams_response["streams"]
                    if not s.get("invite_only", False)
                ]
            else:
                return {"error": "Failed to fetch streams"}

        summary: dict[str, Any] = {
            "total_messages": 0,
            "streams": {},
            "top_senders": {},
            "time_range": f"Last {hours_back} hours",
        }

        for stream_name in streams:
            messages_response = self.get_messages_from_stream(
                stream_name, hours_back=hours_back
            )

            if messages_response.get("result") != "success":
                continue

            messages = messages_response.get("messages", [])
            summary["streams"][stream_name] = {
                "message_count": len(messages),
                "topics": {},
            }

            for msg in messages:
                summary["total_messages"] += 1

                # Count by sender
                sender = msg.get("sender_full_name", "Unknown")
                summary["top_senders"][sender] = (
                    summary["top_senders"].get(sender, 0) + 1
                )

                # Count by topic
                topic = msg.get("subject")
                if topic:
                    topic_count = summary["streams"][stream_name]["topics"].get(
                        topic, 0
                    )
                    summary["streams"][stream_name]["topics"][topic] = topic_count + 1

        # Sort top senders
        summary["top_senders"] = dict(
            sorted(summary["top_senders"].items(), key=lambda x: x[1], reverse=True)[
                :10
            ]
        )

        return summary


# Export list for compatibility wrapper
__all__ = [
    "ZulipClientWrapper",
    "ZulipMessage",
    "ZulipStream",
    "ZulipUser",
]
