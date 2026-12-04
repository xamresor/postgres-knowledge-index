# Single sign-on (OpenID Connect) and SCIM provisioning

People sign in to the KI with their company account: Okta, Microsoft Entra ID, Google Workspace, Keycloak,
or any other OpenID Connect provider. The company needs no login webhook service of its own. Okta and Entra
can also create, disable and remove people in the KI over SCIM 2.0.

Both parts live in the users add-on (`contrib/users`, AGPL like the core). Turn that add-on on first
([the shared server](server.md)): `ki addon install contrib/users`, and point both webhooks at the server
itself (`KI_LOGIN_URL=http://127.0.0.1:8790/local/login`, `KI_PERMISSION_URL=http://127.0.0.1:8790/local/permissions`).

SAML is not supported. It is planned. OpenID Connect already covers Okta, Entra ID, Google and Keycloak.

## How a sign-in works

1. The sign-in page of the admin pages and the browser sign-in page of an agent show a button "Sign in with
   …" that names the provider.
2. The button opens `/sso/start`. The server makes a one-time `state`, a `nonce` and a PKCE verifier, and
   puts a random value in a cookie of the browser (`ki_sso`, 10 minutes). The browser goes to the provider.
   With Postgres (`KI_DATABASE_URL`) the sign-in in progress is kept in the database, so any server
   process may take the callback. Without it, it stays in the memory of one process.
3. The person signs in at the provider. The provider sends the browser back to
   `<KI_PUBLIC_URL>/sso/callback`.
4. The server checks that the `state` is known, unused, not older than 10 minutes, and belongs to the
   cookie of this browser. This comes first: an error sent to the callback counts only after it. The server
   swaps the code for tokens at the provider (with the PKCE verifier and the
   client secret) and checks the ID token (below).
5. The e-mail address of the token is the user name of a new user. The first sign-in creates the user. The
   group map gives the rights, and every later sign-in refreshes them. Once linked, an account is found by
   the provider's subject (`sub`), not by the e-mail.
6. An admin page sign-in opens a session. A sign-in of an agent finishes like a password sign-in: the
   agent gets its code and then its token.

The redirect address is always `<KI_PUBLIC_URL>/sso/callback`. It is never built from the `Host` header of
a request. Without `KI_PUBLIC_URL` single sign-on stays off.

### What the server checks in the ID token

- The signature, with the provider's keys from its JWKS. Accepted: RS256, RS384, RS512 (RSA keys of 2048
  bits or more) and ES256. `none` and HMAC (`HS256`) are refused. A key id the server does not know makes
  one new fetch of the keys (at most once a minute), so the server picks up a key rotation at the provider.
- `iss` is the issuer of the provider's metadata, which must be the configured issuer exactly. A trailing
  slash counts: write `KI_SSO_ISSUER` as the provider's metadata names it.
- `aud` holds the client id. With several audiences, `azp` must be the client id.
- `exp` and `iat` (both required), `nbf` when present, with 60 seconds of clock difference allowed. A date
  that is not a finite number is refused.
- `nonce` is the one of this sign-in.
- The e-mail is in an allowed domain (`KI_SSO_EMAIL_DOMAINS`). An `email_verified: false` is refused.
- The first sign-in binds the account to the provider's subject (`sub`). A later sign-in with the same
  e-mail but another subject is refused: the address may have gone to someone else.
- An account that already exists here (made by an admin, or by SCIM) is linked only when the e-mail is
  trusted. A new account is made only with a trusted e-mail too. See
  [Linking an existing account](#linking-an-existing-account).

### Linking an existing account

Some providers let a person choose any e-mail address. If the server linked an existing account by e-mail
alone, such a person could take the account of an admin. So the server links an existing account only when:

- the ID token says `email_verified: true`, or
- the admin sets `KI_SSO_TRUST_EMAIL=on`.

`email_verified` speaks only of the standard `email` claim. When `KI_SSO_EMAIL_CLAIM` names another claim,
its address counts as verified only when it equals the verified `email`. Else a person who can edit that
other claim could write someone else's address into it.

Otherwise the sign-in is refused with "the identity provider did not confirm that the e-mail address is
yours".

A new account, made from the group map, needs the same trust. The e-mail becomes the user name, and access
from the git host (`KI_HOST_ACCESS`) matches people by that name. So an address nobody vouched for could
pick up another person's repositories. Without trust the sign-in is refused, and the message names
`KI_SSO_TRUST_EMAIL`.

Microsoft Entra ID sends no `email_verified` claim. With Entra, set `KI_SSO_TRUST_EMAIL=on`, or no one
can sign in through it. Set it only when the tenant controls the `email` attribute (people cannot set it
themselves). After the first link the subject identifies the person, so a later change of the e-mail at
the provider does not move the account.

All of this uses the Python standard library. No extra package is needed.

## Settings

Set these in the environment of `ki-http`.

| Variable | Default | Meaning |
|---|---|---|
| `KI_PUBLIC_URL` | — | Required. The public address of the server, for example `https://ki.example.com`. |
| `KI_SSO_ISSUER` | — | Required. The issuer URL of the provider. The server reads `<issuer>/.well-known/openid-configuration`. |
| `KI_SSO_CLIENT_ID` | — | Required. The client id of the KI at the provider. |
| `KI_SSO_CLIENT_SECRET` | — | The client secret. Empty for a public client (PKCE only). |
| `KI_SSO_LABEL` | the issuer's host | The text after "Sign in with". |
| `KI_SSO_SCOPES` | `openid email profile` | The scopes asked for. |
| `KI_SSO_EMAIL_DOMAINS` | any | Allowed e-mail domains, split by commas: `corp.example,corp.example.org`. |
| `KI_SSO_EMAIL_CLAIM` | `email` | The claim with the e-mail address. Another claim's address counts as verified only when it equals the verified `email` claim (or with `KI_SSO_TRUST_EMAIL=on`). |
| `KI_SSO_GROUPS_CLAIM` | `groups` | The claim with the groups. A dotted path works: `realm_access.roles`. |
| `KI_SSO_GROUPS` | — | The group map, inline (below). |
| `KI_SSO_GROUPS_FILE` | — | The group map as a TOML file (below). Adds to `KI_SSO_GROUPS`. |
| `KI_SSO_ONLY` | `off` | `on` switches the password sign-in off. |
| `KI_SSO_TRUST_EMAIL` | `off` | `on`: an e-mail without `email_verified: true` may link an existing account or make a new one (below). |
| `KI_SCIM_TOKEN` | — | Turns SCIM on (below). 32 characters or more. |

The redirect URI to register at the provider: `https://ki.example.com/sso/callback` (your
`KI_PUBLIC_URL` plus `/sso/callback`). If nginx is in front, pass `/sso/` and `/scim/` to the server
(`examples/server/nginx-ki.conf` does).

A setting that is wrong (a missing client id, an issuer that is not https, a group map that cannot be read)
keeps single sign-on off, writes one line to the server log, and shows the error on the Users tab.
`KI_SSO_ONLY=on` still holds then: password sign-in stays off (it fails closed). Sign in with a key.

## The group map

The group map turns the groups of a person into rights: projects, the admin right, and "no source code".

Inline, in `KI_SSO_GROUPS`: entries split by `;` or new lines, each `group=projects[:flags]`.

```bash
KI_SSO_GROUPS='ki-admins=*:admin; ki-dev=api,web; contractors=api:no-source'
```

`projects` is `*` (every project, also projects added later) or names split by commas. The flags are
`admin` and `no-source`. Group names are compared without case.

As a TOML file, in `KI_SSO_GROUPS_FILE` (use it for group names with `;`, `=` or `:`):

```toml
[groups."ki-admins"]
projects = "*"
admin = true

[groups."Platform Team"]
projects = ["api", "web"]

[groups."Contractors"]
projects = ["api"]
no_source = true

[groups."*"]          # every person who passes the domain check
projects = ["docs"]
```

How rights add up when a person is in several groups:

- Projects: all projects of all matched groups. `*` wins.
- Admin: when any matched group gives it.
- No source code: when any matched group says `no-source`. It fails closed: a person in `contractors` (no-source) and in `*` gets no source code.

The group `*` matches every person who passes the domain check. Use it for Google Workspace, whose ID
token has no groups.

**With a group map**, the groups decide. The first sign-in creates the user. Every sign-in writes the rights
again, so a change on the Users page lasts only until the next sign-in. A person in no group of the map is
refused, and loses every right at once: the existing tokens of that person get `403`. A sign-in that changes
the rights drops the verdicts the server cached for the tokens, so the change holds at once. With SCIM on,
the sign-in reads the SCIM groups and writes the rights in one transaction: a SCIM change that lands at the
same moment is not undone.

**Without a group map**, the provider only proves who the person is. An admin adds the person on the Users
page first and gives the rights there. A person the admin did not add is refused. Linking that account
needs a trusted e-mail ([above](#linking-an-existing-account)).

**A person the map refuses gets nothing from the git host either.** With access from the git host on
(`union` mode), the group map still wins: a person in no group of the map gets `403`, and "no source
code" stays set while the denial lasts. An admin who gives rights by hand on the Users page ends the denial.

## Password sign-in off

`KI_SSO_ONLY=on` removes the password form from both sign-in pages and makes the login webhook refuse
passwords. "Forgot the password?" goes away, and a new user gets no password mail.

A key still works in the password field. This is the way in when the provider is down. Make a key for an
admin on the server:

```bash
python3 contrib/users/plugin.py key admin@corp.example
```

Then open "Sign in with a key" on the sign-in page and paste the key.

## SCIM 2.0 provisioning

With SCIM, the provider tells the KI who joins, who leaves and who is in which group. Turn it on with a
long random token:

```bash
KI_SCIM_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
```

The base URL for the provider is `https://ki.example.com/scim/v2`. Every request needs
`Authorization: Bearer <KI_SCIM_TOKEN>`. Without `KI_SCIM_TOKEN` the endpoint answers `404`.

| Request | What it does |
|---|---|
| `GET /scim/v2/Users?filter=userName eq "ann@corp.example"` | list; filters `userName eq` and `externalId eq` |
| `GET /scim/v2/Users/<id>` | one user |
| `POST /scim/v2/Users` | create (`userName` is the e-mail; the domain check applies) |
| `PUT /scim/v2/Users/<id>` | replace; only `active` and `externalId` are kept (a missing `externalId` removes it) |
| `PATCH /scim/v2/Users/<id>` | `active: false` deactivates; another `userName` is refused (`400 mutability`); profile attributes are accepted and ignored; any other attribute is refused (`400 invalidPath`) |
| `DELETE /scim/v2/Users/<id>` | remove the user |
| `GET /scim/v2/Groups`, `GET /scim/v2/Groups/<id>` | groups; filter `displayName eq` |
| `POST /scim/v2/Groups`, `PUT`, `PATCH`, `DELETE` | create a group, change its members or name, remove it; a `displayName` another group has (case ignored) is refused (`409 uniqueness`) |
| `GET /scim/v2/ServiceProviderConfig` | what this endpoint supports |
| `GET /scim/v2/Schemas`, `GET /scim/v2/Schemas/<id>` | the User and Group attributes this endpoint keeps |

A `PATCH` path may carry the schema, as RFC 7644 allows: `urn:ietf:params:scim:schemas:core:2.0:User:active`
works like `active`. The same holds for the keys of a value object. Profile attributes are accepted and
change nothing: `name`, `displayName`, `nickName`, `title`, `emails`, `phoneNumbers`, `addresses`, `roles`,
`entitlements` and the like, and the enterprise extension (`department`, `manager`…). The rights come only
from the groups. Any other path (`password`, `groups`, an unknown schema) answers `400 invalidPath`. It
never answers `200` for a change it did not make. `active`, `userName` and `externalId` take no subpath:
`active.anything` answers `400 invalidPath` and changes nothing. A group `PATCH` takes `members`,
`displayName` and `externalId`, also with the Group schema in front; other paths and value keys (another
schema, a subpath) answer `400`. A filter value with a bad escape answers `400 invalidFilter`.

A `POST` that creates a user or a group answers `201` with a `Location` header. A request that fails
(`4xx`) changes nothing: a `PATCH` with `active: false` and a bad operation ends no token and no session.

**Deactivation ends access at once.** A deactivated or deleted user loses every token (keys, agent sign-ins,
page sign-ins) and every open session of the admin pages. A user who is active again signs in anew.

**Groups feed the same group map.** A group's display name goes through `KI_SSO_GROUPS` /
`KI_SSO_GROUPS_FILE`. A change of membership changes the member's rights at once. With SCIM on, the SCIM
groups decide the rights, also at a sign-in; the groups claim of the ID token is then only recorded. So set
the map with the names the provider pushes (Entra pushes display names, not object ids).

Without a group map, SCIM creates, deactivates and removes people, and an admin gives the rights.

Not supported: bulk requests, sorting, ETags, password changes, renaming a user (`userName` cannot change:
delete the user and create it again), and filters other than `eq` on the attributes above.

## Okta

1. Admin Console, **Applications → Create App Integration**: OIDC, Web Application.
2. Sign-in redirect URI: `https://ki.example.com/sso/callback`. Grant type: Authorization Code. Assign the
   people or groups who may use the KI.
3. Groups in the ID token. With the org authorization server: on the app's **Sign On** tab, set the groups
   claim (type Filter, name `groups`, for example "Starts with `ki-`"), and add `groups` to the scopes. With
   a custom authorization server (`/oauth2/default`): add a claim `groups` of value type Groups, included in
   the ID token.
4. Settings:

```bash
KI_SSO_ISSUER=https://corp.okta.com              # or https://corp.okta.com/oauth2/default
KI_SSO_CLIENT_ID=0oa...
KI_SSO_CLIENT_SECRET=...
KI_SSO_LABEL=Okta
KI_SSO_SCOPES="openid email profile groups"      # org authorization server
KI_SSO_EMAIL_DOMAINS=corp.example
KI_SSO_GROUPS='ki-admins=*:admin; ki-dev=api,web'
```

SCIM: turn on SCIM provisioning for the app (General → Provisioning: SCIM). SCIM connector base URL
`https://ki.example.com/scim/v2`, unique identifier field `userName`, authentication mode HTTP Header with
the `KI_SCIM_TOKEN`. Under **To App**, turn on Create Users and Deactivate Users. Push the `ki-…` groups on
the **Push Groups** tab.

## Microsoft Entra ID

1. **App registrations → New registration.** Redirect URI, platform Web:
   `https://ki.example.com/sso/callback`.
2. **Certificates & secrets**: a new client secret.
3. **Token configuration**: add the optional claim `email` to the ID token, and add a groups claim. Choose
   "Groups assigned to the application": a person in more than 200 groups otherwise gets no groups in the
   token at all. The ID token then holds group object ids, so the map names object ids.
4. Settings (use the tenant id, not `common`: the issuer must be one tenant):

```bash
KI_SSO_ISSUER=https://login.microsoftonline.com/<tenant-id>/v2.0
KI_SSO_CLIENT_ID=<application (client) id>
KI_SSO_CLIENT_SECRET=...
KI_SSO_LABEL="Microsoft"
KI_SSO_EMAIL_DOMAINS=corp.example
KI_SSO_GROUPS='8a3f...-object-id=*:admin; 51c2...-object-id=api,web'
```

A person without a mailbox may have no `email` claim. `KI_SSO_EMAIL_CLAIM=preferred_username` uses the
sign-in name instead. That name is not a verified address; the domain check still applies.

Entra sends no `email_verified` claim. To make new accounts from the group map, and to link people who
already have an account here, set `KI_SSO_TRUST_EMAIL=on` ([Linking an existing account](#linking-an-existing-account)).

SCIM: **Enterprise applications → New application → Create your own application** (non-gallery). Under
**Provisioning**, mode Automatic, Tenant URL `https://ki.example.com/scim/v2`, Secret Token the
`KI_SCIM_TOKEN`, then Test Connection. Entra pushes group display names, so with SCIM on the map names
display names, not object ids.

## Google Workspace

1. Google Cloud console, **APIs & Services → OAuth consent screen**: user type Internal.
2. **Credentials → Create credentials → OAuth client ID**: Web application. Authorized redirect URI:
   `https://ki.example.com/sso/callback`.
3. Settings:

```bash
KI_SSO_ISSUER=https://accounts.google.com
KI_SSO_CLIENT_ID=....apps.googleusercontent.com
KI_SSO_CLIENT_SECRET=...
KI_SSO_LABEL=Google
KI_SSO_EMAIL_DOMAINS=corp.example
KI_SSO_GROUPS='*=api,web'          # Google sends no groups: everyone of the domain gets these
```

Google's ID token has no groups. Either give every person of the domain the same rights with the group `*`,
or leave the map empty and add people on the Users page. Google Workspace offers automatic provisioning
only for apps of its own catalog, so SCIM is not used with Google here.

## Keycloak

1. In the realm, **Clients → Create client**: OpenID Connect, client id `ki`. Client authentication on,
   Standard flow on. Valid redirect URIs: `https://ki.example.com/sso/callback`. Under Advanced, set PKCE
   method S256.
2. **Credentials** tab: the client secret.
3. Groups in the ID token: **Client scopes → ki-dedicated → Add mapper → By configuration → Group
   Membership**. Token claim name `groups`, Full group path off, Add to ID token on. Or use realm roles:
   turn on "Add to ID token" for the realm roles mapper and set `KI_SSO_GROUPS_CLAIM=realm_access.roles`.
4. Settings:

```bash
KI_SSO_ISSUER=https://keycloak.corp.example/realms/corp
KI_SSO_CLIENT_ID=ki
KI_SSO_CLIENT_SECRET=...
KI_SSO_LABEL=Keycloak
KI_SSO_GROUPS='ki-admins=*:admin; ki-dev=api,web'
```

## Limits

- A sign-in in progress lives for 10 minutes. With Postgres it is in the database, and any `ki-http`
  process may take the callback. With the file backend it is in the memory of one process: with several
  processes behind one address the callback must reach the process that started it (sticky sessions), or
  the person sees "start again".
- One provider per server.
- The admin session after a sign-in still follows the session rules of the admin pages (15 idle minutes,
  8 hours at most). An agent's sign-in token follows the rules of the users add-on.
- The provider's access and refresh tokens are not kept. The KI asks the provider only at sign-in. A person
  removed at the provider keeps working with existing KI tokens until SCIM deactivates them, an admin
  disables them, or the next sign-in finds no group.
