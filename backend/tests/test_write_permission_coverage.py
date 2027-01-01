"""Every mutating route declares an explicit permission decision.

This is the test the codebase was missing, and the reason it was missing is
the reason it is worth having: the write gate is a **dependency wrapper**,
so `require_write` appears in one file and grepping the routes for it
returns nothing. An audit did exactly that and reported that none of the
111 write routes were gated, when 85 of them were. The claim propagated
into three documents before someone re-read the code by hand.

So this walks the dependency graph the way the framework does, and answers
the question mechanically instead of leaving it to memory.

**It asserts the property, not the mechanism.** The rule is "a mutating
route reaches some recognised permission decision", with the recognised set
in `WRITE_GATES` below. Permissions may later become per-action, per-module
or per-view; when a narrower guard exists, it is added to that set and this
test keeps holding. Phrasing it as "must depend on
`current_writable_workspace`" would make the test an obstacle to the very
change it should survive.
"""
import pytest
from fastapi.routing import APIRoute

from app.core.auth import current_superuser
from app.main import app

MUTATING = {"POST", "PATCH", "PUT", "DELETE"}

#: Dependencies that constitute a workspace write decision. Add to this set
#: when a narrower gate is introduced — never loosen the assertion instead.
WRITE_GATES = {"current_writable_workspace"}

#: Mutating routes that are legitimately not workspace-write-gated, each with
#: the reason. This is not a list of exceptions to tolerate; it is the
#: inventory of everything that will need re-deciding when permissions get
#: finer, which is why the reason is stored next to the path.
ALLOWLIST: dict[tuple[str, str], str] = {
    # Not workspace-scoped: the actor is the user, on their own account.
    ("PATCH", "/api/users/me"): "the requester's own user record",
    # Marks that the requester saw a conversation (a read receipt, ADR 0068):
    # it changes nothing of the workspace, and only the owner's counts.
    ("POST", "/api/agents/conversations/{conversation_id}/read"): "the requester's own read receipt",
    # What an agent remembers about the requester (ADR 0071) is theirs, viewers
    # included; the routes check the write hold, and require write access for
    # what the agent knows in general, themselves.
    ("POST", "/api/agents/memory"): "the requester's own memory entries; general ones checked in the route",
    ("PATCH", "/api/agents/memory/{memory_id}"): "the requester's own memory entries; general ones checked in the route",
    ("DELETE", "/api/agents/memory/{memory_id}"): "the requester's own memory entries; general ones checked in the route",
    # A widget's action (ADR 0116) has the plugin's code work something out and
    # answer: a calculation with data the requester can read anyway.
    ("POST", "/api/plugins/{owner}/{name}/actions/{key}"): "calculates and changes nothing; viewers included",
    # An address an administrator asked for, applied or declined by the person
    # whose account it is. Account-level like the one above, never a workspace.
    ("POST", "/api/users/me/email-change"): "the requester's own account address",
    ("DELETE", "/api/users/me/email-change"): "the requester's own account address",
    ("POST", "/2fa/setup"): "the requester's own second factor",
    ("POST", "/2fa/enable"): "the requester's own second factor",
    ("POST", "/2fa/disable"): "the requester's own second factor",
    ("POST", "/2fa/verify"): "unauthenticated step of the requester's own login",
    ("POST", "/passkeys/register/options"): "the requester's own credentials",
    ("POST", "/passkeys/register/verify"): "the requester's own credentials",
    ("DELETE", "/passkeys/{passkey_id}"): "the requester's own credentials",
    ("POST", "/passkeys/authenticate/options"): "unauthenticated: this is how you log in",
    ("POST", "/passkeys/authenticate/verify"): "unauthenticated: this is how you log in",
    ("POST", "/passkeys/2fa/options"): "unauthenticated step of login",
    ("POST", "/passkeys/2fa/verify"): "unauthenticated step of login",
    ("POST", "/api/auth/oidc/app-token"): "unauthenticated step of login: an app redeems its one-time code",
    ("POST", "/login"): "unauthenticated by definition",
    ("POST", "/logout"): "unauthenticated by definition",
    ("POST", "/register"): "unauthenticated by definition",
    ("POST", "/forgot-password"): "unauthenticated by definition",
    ("POST", "/reset-password"): "unauthenticated by definition",
    ("POST", "/api/setup/create-admin"): "first-run bootstrap, refuses once a user exists",
    # Instance administration: gated by `current_superuser`, not by workspace.
    ("POST", "/api/admin/users"): "superuser-gated instance administration",
    ("PATCH", "/api/admin/users/{user_id}"): "superuser-gated instance administration",
    ("DELETE", "/api/admin/users/{user_id}"): "superuser-gated instance administration",
    ("PATCH", "/api/admin/settings/{key}"): "superuser-gated instance administration",
    ("DELETE", "/api/admin/settings/{key}"): "superuser-gated instance administration",
    ("PATCH", "/api/admin/provider-settings/{provider}"): "superuser-gated instance administration",
    ("PUT", "/api/admin/email"): "superuser-gated instance administration",
    ("PUT", "/api/admin/provider-settings/{provider}/workspaces/{workspace_id}"): "superuser-gated instance administration",
    ("DELETE", "/api/admin/provider-settings/{provider}/workspaces/{workspace_id}"): "superuser-gated instance administration",
    ("PUT", "/api/admin/provider-settings/{provider}/workspaces/{workspace_id}/members/{user_id}"): "superuser-gated instance administration",
    ("DELETE", "/api/admin/provider-settings/{provider}/workspaces/{workspace_id}/members/{user_id}"): "superuser-gated instance administration",
    ("PATCH", "/api/admin/workspaces/{workspace_id}/status"): "superuser-gated instance administration",
    # Workspace administration: uses its own, stricter owner floor via
    # `require_membership(min_role="owner")` inside the handler. Converting
    # these to the write gate would *widen* access, since editors can write.
    ("POST", "/api/workspaces"): "creates the workspace there is no membership in yet",
    ("PATCH", "/api/workspaces/{workspace_id}"): "owner floor inside the handler",
    ("POST", "/api/workspaces/{workspace_id}/archive"): "owner floor inside the handler",
    ("POST", "/api/workspaces/{workspace_id}/invitations"): "owner floor inside the handler",
    ("DELETE", "/api/workspaces/{workspace_id}/invitations/{invitation_id}"): "owner floor inside the handler",
    # The invited person is not a member yet: the token names the workspace,
    # and acceptance checks the address, the suspension and the member limit.
    ("POST", "/api/invitations/accept"): "joins the workspace the token names; no membership yet",
    ("POST", "/api/invitations/accept-new"): "creates the account the token was sent to; no session yet",
    ("PATCH", "/api/workspaces/{workspace_id}/members/{member_user_id}"): "owner floor inside the handler",
    ("DELETE", "/api/workspaces/{workspace_id}/members/{member_user_id}"): "owner floor inside the handler",
    # Deliberate: a POST that persists nothing. See the comment on the route.
    ("POST", "/api/transactions/import/preview"): "parses an upload and returns a preview; writes nothing",
    # Same shape for investment orders: the upload has to be a body, and the
    # dry run only reports what an import would do.
    ("POST", "/api/assets/import/preview"): "parses an upload and returns a preview; writes nothing",
    # And for a rule being written: the draft has to be a body, and the answer
    # is which existing transactions it would match. Reads rules' own scope.
    ("POST", "/api/fiscal-documents/issuers/{key}/options"): "looks up what a code is called; writes nothing",
    ("POST", "/api/rules/preview"): "evaluates an unsaved rule against transactions; writes nothing",
    # A read that is a POST so a payment's amount and dates stay out of the
    # query string. Same read permission as GET /api/reports/cash-flow.
    ("POST", "/api/reports/cash-flow/scenario"): "projects the cash flow with one payment moved; writes nothing",
    ("POST", "/api/backups/preview-upload"): "parses an uploaded archive and returns a preview; writes nothing",
    # A read that has to be a POST: the backup password belongs in a body,
    # not in a query string. Same read permission as GET /api/export/backup.
    ("POST", "/api/export/backup"): "exports the workspace it can already read; writes nothing",
    # The agents surface, mounted only when AGENTS_ENABLED is on (the test
    # suite turns it on so these are always covered). An LLM connection is
    # the requester's own credential — scoped by `user.id`, never by
    # workspace — so it belongs to the same family as passkeys rather than
    # to workspace data.
    ("POST", "/api/agents/connections"): "the requester's own LLM credentials",
    ("PATCH", "/api/agents/connections/{conn_id}"): "the requester's own LLM credentials",
    ("DELETE", "/api/agents/connections/{conn_id}"): "the requester's own LLM credentials",
    ("POST", "/api/agents/connections/{conn_id}/test"): "probes the requester's own credential",
    # Global, not workspace data: FX rates are shared by the whole instance.
    # The manual refresh is an administrator action since #636 (the provider
    # app id is the instance's, and a success clears the quota pause), and it
    # reuses a day already stored, so it writes no workspace data either.
    ("POST", "/api/fx-rates/refresh"): "instance-wide FX refresh, admin-only, no workspace data",
    # A member's own credentials. Any member may issue one, but its scopes are
    # capped by their role (a viewer only gets read scopes) and every request
    # made with it still runs under that role. Revoking is limited to one's
    # own tokens unless the member is an owner.
    ("POST", "/api/access-tokens"): "the requester's own token, scopes capped by their role",
    ("DELETE", "/api/access-tokens/{token_id}"): "the requester's own token, or any as owner",
    ("POST", "/api/notifications/{notification_id}/read"): "per-user read state, any member",
    ("PUT", "/api/notifications/preferences/{kind:path}/{channel}"): "the requester's own preference, any member",
    ("POST", "/api/notifications/read-all"): "per-user read state, any member",
    # How a member arranged their own view of the workspace (dashboard
    # widgets, listed reports), keyed by their user id. Workspace data is
    # untouched, so a viewer may arrange their view too.
    ("PUT", "/api/ui/layouts/{surface}"): "the requester's own view of the workspace, no workspace data",
    ("DELETE", "/api/ui/layouts/{surface}"): "the requester's own view of the workspace, no workspace data",
    # The operator of a managed instance, by OPERATOR_TOKEN and never by a
    # user: the customer's administrator must not reach these (ADR 0049).
    ("PUT", "/api/operator/quotas/{user_id}"): "operator-token-gated per-account limits, no user",
    ("POST", "/api/operator/quotas/{user_id}/fit-check"): "operator-token-gated read of the account's counts",
    ("PUT", "/api/operator/quotas/{user_id}/excess-date"): "operator-token-gated date an excess takes effect (ADR 0055)",
    ("PUT", "/api/operator/modules/{user_id}"): "operator-token-gated per-account module list, no user",
    ("POST", "/api/operator/accounts"): "operator-token-gated opening of a new account, no user (#1965)",
    ("POST", "/api/operator/accounts/{user_id}/first-access-link"): "operator-token-gated resend of the first-access link (#1967)",
    ("PUT", "/api/operator/quota-defaults"): "operator-token-gated default limits, no user",
    ("DELETE", "/api/operator/quota-defaults"): "operator-token-gated default limits, no user",
    ("PUT", "/api/operator/accounts/{user_id}/suspension"): "operator-token-gated suspension of an account (#1970)",
    ("DELETE", "/api/operator/accounts/{user_id}/suspension"): "operator-token-gated lift of an account's suspension (#1970)",
    ("PUT", "/api/operator/accounts/{user_id}/closing"): "operator-token-gated scheduling of an account's closing (#1974)",
    ("DELETE", "/api/operator/accounts/{user_id}/closing"): "operator-token-gated undo of an account's closing (#1974)",
    ("POST", "/api/operator/accounts/{user_id}/close"): "operator-token-gated closing of an account (#1974)",
    # Pluggy's notification: no user and no session, checked by its HMAC
    # signature over the raw body; it only queues a re-read of the item
    # Pluggy names (#2210). Mounted when PLUGGY_WEBHOOK_SECRET is set, which
    # the test process does.
    ("POST", "/api/webhooks/pluggy"): "HMAC-signed provider webhook, no user session (#2210)",
}

# Gated by the operator's token instead of a user (ADR 0049).
OPERATOR_ROUTES = {
    ("PUT", "/api/operator/quotas/{user_id}"),
    ("POST", "/api/operator/quotas/{user_id}/fit-check"),
    ("PUT", "/api/operator/quotas/{user_id}/excess-date"),
    ("PUT", "/api/operator/modules/{user_id}"),
    ("POST", "/api/operator/accounts"),
    ("POST", "/api/operator/accounts/{user_id}/first-access-link"),
    ("PUT", "/api/operator/quota-defaults"),
    ("DELETE", "/api/operator/quota-defaults"),
    ("PUT", "/api/operator/accounts/{user_id}/suspension"),
    ("DELETE", "/api/operator/accounts/{user_id}/suspension"),
    ("PUT", "/api/operator/accounts/{user_id}/closing"),
    ("DELETE", "/api/operator/accounts/{user_id}/closing"),
    ("POST", "/api/operator/accounts/{user_id}/close"),
}

# These routes establish authentication (or end it), so requiring an existing
# user would prevent the operation. All other exemptions still require a user.
PUBLIC_ROUTES = {
    ("POST", path) for path in (
        "/login", "/logout", "/register", "/forgot-password", "/reset-password",
        "/2fa/verify", "/passkeys/authenticate/options", "/passkeys/authenticate/verify",
        "/passkeys/2fa/options", "/passkeys/2fa/verify", "/api/setup/create-admin",
        "/api/invitations/accept-new", "/api/webhooks/pluggy", "/api/auth/oidc/app-token",
    )
}
WORKSPACE_READ_ROUTES = {
    ("POST", path) for path in (
        "/api/transactions/import/preview", "/api/assets/import/preview",
        "/api/rules/preview", "/api/export/backup",
        "/api/reports/cash-flow/scenario",
        "/api/fiscal-documents/issuers/{key}/options",
    )
}


def _api_routes(routes):
    """Descend through FastAPI's lazily-included routers.

    Routers are wrapped in `_IncludedRouter` rather than being flattened into
    `app.routes`, so a naive pass over `app.routes` finds four routes and
    concludes there is nothing to check.
    """
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        included = getattr(route, "original_router", None)
        if included is not None:
            yield from _api_routes(included.routes)


def _dependency_names(route: APIRoute) -> set[str]:
    seen: set[int] = set()
    stack = [route.dependant]
    names: set[str] = set()
    while stack:
        dependant = stack.pop()
        if id(dependant) in seen:
            continue
        seen.add(id(dependant))
        if dependant.call is not None:
            names.add(getattr(dependant.call, "__name__", str(dependant.call)))
            # fastapi-users gives active-user and superuser closures the same
            # name; compare identity before recording the stricter decision.
            if dependant.call is current_superuser:
                names.add("current_superuser")
        stack.extend(dependant.dependencies)
    return names


def _mutating_routes():
    for route in _api_routes(app.routes):
        for method in sorted(getattr(route, "methods", set()) & MUTATING):
            yield method, route.path, route


ALL_MUTATING = sorted({(m, p) for m, p, _ in _mutating_routes()})


def test_the_walk_actually_finds_the_routes():
    """Guards the guard. If route discovery silently returns nothing — a
    FastAPI internal renamed, say — every assertion below would pass on an
    empty set and this file would be decoration."""
    assert len(ALL_MUTATING) > 100, f"only found {len(ALL_MUTATING)} mutating routes"


@pytest.mark.parametrize(
    "method,path", ALL_MUTATING, ids=[f"{m} {p}" for m, p in ALL_MUTATING]
)
def test_a_mutating_route_declares_a_permission_decision(method, path):
    route = next(r for m, p, r in _mutating_routes() if (m, p) == (method, path))
    names = _dependency_names(route)
    if (method, path) in ALLOWLIST:
        assert ALLOWLIST[(method, path)].strip(), "an exemption needs a reason"
        assert not names & WRITE_GATES, "remove the redundant write-gate exemption"
        if (method, path) in OPERATOR_ROUTES:
            assert "operator_only" in names, "operator routes require the operator token"
            assert "current_user_dependency" not in names, "no user, not even a superuser, reaches these"
        elif (method, path) in PUBLIC_ROUTES:
            assert "current_user_dependency" not in names, "login cannot require an existing user"
        else:
            assert "current_user_dependency" in names, "the exemption still requires authentication"
        if (method, path) in WORKSPACE_READ_ROUTES:
            assert "current_workspace" in names, "read-only does not mean cross-workspace"
        if path.startswith("/api/admin/"):
            assert "current_superuser" in names, "instance administration requires a superuser"
        return
    assert names & WRITE_GATES, (
        f"{method} {path} mutates but reaches no write gate.\n"
        f"Add `ctx: WorkspaceContext = Depends(current_writable_workspace)`, "
        f"or add it to ALLOWLIST in this file with the reason it is exempt."
    )


def test_the_allowlist_has_no_stale_entries():
    """An allowlisted route that no longer exists — renamed, deleted, or since
    gated — is a stale exemption that would silently cover a future route
    reusing the path."""
    stale = sorted(set(ALLOWLIST) - set(ALL_MUTATING))
    assert stale == [], f"allowlist entries matching no route: {stale}"
    assert PUBLIC_ROUTES | WORKSPACE_READ_ROUTES <= set(ALLOWLIST)


def test_nothing_allowlisted_is_already_gated():
    """The opposite drift: a route that gained the gate but kept its
    exemption. Harmless at runtime, misleading to read."""
    redundant = [
        (m, p) for (m, p) in ALLOWLIST
        if any(
            _dependency_names(r) & WRITE_GATES
            for mm, pp, r in _mutating_routes() if (mm, pp) == (m, p)
        )
    ]
    assert redundant == [], (
        f"these are gated and no longer need an allowlist entry: {redundant}"
    )
