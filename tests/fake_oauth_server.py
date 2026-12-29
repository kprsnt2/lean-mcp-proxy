"""An MCP server that demands sign-in, with its own tiny sign-in service that says yes at once.

    python fake_oauth_server.py PORT [SECONDS_A_TOKEN_LASTS] [PRESET_CLIENT_PORT]

With a PRESET_CLIENT_PORT it refuses self-registration, as office sign-in services often do,
and knows one client, "preset-client", that returns to that port.
"""

import secrets
import sys
import time

from mcp.server.auth.provider import AccessToken, AuthorizationCode, RefreshToken, construct_redirect_uri
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.server.mcpserver import MCPServer
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

PORT = int(sys.argv[1])
LIFETIME = int(sys.argv[2]) if len(sys.argv) > 2 else 3600
PRESET = int(sys.argv[3]) if len(sys.argv) > 3 else 0


class SignInService:
    def __init__(self):
        self.clients, self.codes, self.access, self.refresh = {}, {}, {}, {}
        if PRESET:
            self.clients["preset-client"] = OAuthClientInformationFull(
                client_id="preset-client",
                redirect_uris=[f"http://localhost:{PRESET}/callback"],
                grant_types=["authorization_code", "refresh_token"],
                token_endpoint_auth_method="none",
                scope="mcp",
            )

    async def get_client(self, client_id):
        return self.clients.get(client_id)

    async def register_client(self, client_info):
        self.clients[client_info.client_id] = client_info

    async def authorize(self, client, params):
        code = secrets.token_urlsafe(16)
        self.codes[code] = AuthorizationCode(
            code=code,
            scopes=params.scopes or ["mcp"],
            expires_at=time.time() + 60,
            client_id=client.client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
        )
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def load_authorization_code(self, client, code):
        return self.codes.get(code)

    def issue(self, client_id, scopes):
        access, refresh = secrets.token_urlsafe(16), secrets.token_urlsafe(16)
        expires = int(time.time()) + LIFETIME
        self.access[access] = AccessToken(token=access, client_id=client_id, scopes=scopes, expires_at=expires)
        self.refresh[refresh] = RefreshToken(token=refresh, client_id=client_id, scopes=scopes)
        return OAuthToken(access_token=access, expires_in=LIFETIME, refresh_token=refresh, scope=" ".join(scopes))

    async def exchange_authorization_code(self, client, authorization_code):
        self.codes.pop(authorization_code.code, None)
        return self.issue(client.client_id, authorization_code.scopes)

    async def load_refresh_token(self, client, refresh_token):
        return self.refresh.get(refresh_token)

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        self.refresh.pop(refresh_token.token, None)
        print("renewed", file=sys.stderr, flush=True)
        return self.issue(client.client_id, scopes or refresh_token.scopes)

    async def load_access_token(self, token):
        found = self.access.get(token)
        return found if found and found.expires_at > time.time() else None

    async def revoke_token(self, token):
        pass


base = f"http://127.0.0.1:{PORT}"
mcp = MCPServer(
    "secure",
    auth_server_provider=SignInService(),
    auth=AuthSettings(
        issuer_url=base,
        resource_server_url=f"{base}/mcp",
        required_scopes=["mcp"],
        client_registration_options=ClientRegistrationOptions(
            enabled=not PRESET, valid_scopes=["mcp"], default_scopes=["mcp"]
        ),
    ),
)


@mcp.tool()
def whoami() -> str:
    """Say who is signed in."""
    return "signed in"


mcp.run(transport="streamable-http", host="127.0.0.1", port=PORT)
