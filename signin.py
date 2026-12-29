"""Browser sign-in (OAuth) for servers reached by URL.

`lean-mcp-proxy login servers.json NAME` signs in once. The tokens go in a file that only
you can read, and are renewed from it while the proxy runs. The model never sees them.
The protocol itself (discovery, registration, PKCE) is the MCP library's OAuth client.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import anyio
from mcp.client.auth import OAuthClientProvider
from mcp.shared.auth import (
    AuthorizationCodeResult,
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthMetadata,
    OAuthToken,
    ProtectedResourceMetadata,
)

PORT = 33418  # the browser returns to http://localhost:PORT/callback


class SignInNeeded(Exception):
    """A person has to sign in, which can't happen while an app is running the proxy."""


def folder() -> Path:
    return Path(os.environ.get("LEAN_MCP_HOME") or Path.home() / ".lean-mcp-proxy")


class Store:
    """What is saved for one server address, in one file. It is also the library's token storage."""

    def __init__(self, url: str, client: OAuthClientInformationFull | None = None):
        self.path = folder() / f"{hashlib.sha256(url.encode()).hexdigest()[:24]}.json"
        self.client = client  # registered by hand and given in the config, so not saved here
        self.context: Any = None  # the provider's state, for what renewing needs later

    def read(self) -> dict[str, Any]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def write(self, **values: Any) -> None:
        data = {**self.read(), **values}
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        draft = self.path.with_suffix(f".{os.getpid()}.tmp")
        handle = os.fdopen(os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8")
        with handle:
            json.dump(data, handle)
        os.replace(draft, self.path)

    def forget(self) -> None:
        self.path.unlink(missing_ok=True)

    def signed_in(self) -> bool:
        return "tokens" in self.read()

    async def get_tokens(self) -> OAuthToken | None:
        saved = self.read().get("tokens")
        return OAuthToken.model_validate(saved) if saved else None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        values: dict[str, Any] = {
            "tokens": tokens.model_dump(mode="json", exclude_none=True),
            "expires_at": time.time() + int(tokens.expires_in) if tokens.expires_in else None,
        }
        if self.context:
            if self.context.oauth_metadata:
                values["oauth_metadata"] = self.context.oauth_metadata.model_dump(mode="json", exclude_none=True)
            if self.context.protected_resource_metadata:
                resource = self.context.protected_resource_metadata
                values["resource_metadata"] = resource.model_dump(mode="json", exclude_none=True)
            values["auth_server_url"] = self.context.auth_server_url
        self.write(**values)

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        if self.client:
            return self.client
        saved = self.read().get("client")
        return OAuthClientInformationFull.model_validate(saved) if saved else None

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self.write(client=client_info.model_dump(mode="json", exclude_none=True))


class SavedSignIn(OAuthClientProvider):
    """The library's OAuth client, made to carry on after a restart.

    On its own it reloads the tokens but not when they run out or where to renew them, so it
    would ask for a new sign-in instead. tests/test_signin.py fails if the library changes.
    """

    def __init__(self, url: str, store: Store, *, scope: str | None, **options: Any):
        super().__init__(url, storage=store, **options)
        self.store, self.scope = store, scope
        store.context = self.context

    async def _initialize(self) -> None:
        await super()._initialize()
        saved = self.store.read()
        self.context.token_expiry_time = saved.get("expires_at")
        self.context.auth_server_url = saved.get("auth_server_url")
        if "oauth_metadata" in saved:
            self.context.oauth_metadata = OAuthMetadata.model_validate(saved["oauth_metadata"])
        if "resource_metadata" in saved:
            resource = ProtectedResourceMetadata.model_validate(saved["resource_metadata"])
            self.context.protected_resource_metadata = resource

    async def _perform_authorization_code_grant(self) -> tuple[str, str]:
        if self.scope:  # a scope in the config wins over the server's suggestion
            self.context.client_metadata.scope = self.scope
        return await super()._perform_authorization_code_grant()


class Browser:
    """Opens the sign-in page, and serves the one page the browser comes back to, on this computer only."""

    def __init__(self, port: int):
        self.answer: dict[str, str] = {}
        self.arrived = threading.Event()
        browser = self

        class Page(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                url = urlsplit(self.path)
                query = {key: values[0] for key, values in parse_qs(url.query).items()}
                if url.path != "/callback" or not ("code" in query or "error" in query):
                    self.send_error(404)
                    return
                body = b"Signed in. You can close this tab." if "code" in query else b"Sign-in failed."
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                browser.answer = query
                browser.arrived.set()

            def log_message(self, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Page)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    async def open(self, url: str) -> None:
        self.arrived.clear()
        print(f"Opening your browser to sign in. If it doesn't open, go to:\n\n{url}\n", flush=True)
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()

    async def wait(self) -> AuthorizationCodeResult:
        if not await anyio.to_thread.run_sync(self.arrived.wait, 600):
            raise SignInNeeded("gave up waiting for the browser")
        if "code" not in self.answer:
            raise SignInNeeded(f"{self.answer.get('error')}: {self.answer.get('error_description', '')}")
        return AuthorizationCodeResult(
            code=self.answer["code"], state=self.answer.get("state"), iss=self.answer.get("iss")
        )

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def provider(url: str, options: dict[str, Any], browser: Browser | None = None) -> SavedSignIn:
    """The auth for one server. Without a browser it can use and renew tokens, but not ask for new ones.

    `options` is the server's "oauth" object: client_id, client_secret, scope and port, all optional.
    """
    port = int(options.get("port") or PORT)
    secret = options.get("client_secret")
    metadata = OAuthClientMetadata(
        client_name="lean-mcp-proxy",
        redirect_uris=[f"http://localhost:{port}/callback"],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="client_secret_post" if secret else "none",
        scope=options.get("scope"),
    )
    client = None
    if options.get("client_id"):
        client = OAuthClientInformationFull(
            **metadata.model_dump(exclude_none=True), client_id=options["client_id"], client_secret=secret
        )

    async def refuse(*_: Any) -> Any:
        raise SignInNeeded("sign-in needed")

    return SavedSignIn(
        url,
        Store(url, client),
        scope=options.get("scope"),
        client_metadata=metadata,
        redirect_handler=browser.open if browser else refuse,
        callback_handler=browser.wait if browser else refuse,
    )
