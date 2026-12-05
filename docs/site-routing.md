# Site Routing

Site routing turns the object server into a webserver: clean public URLs
(`/about`, `/articles/{uuid}`) resolve to objects, so a whole website can be
built, edited, and rolled back through the normal object loop with no deploy
step and no per-page reverse-proxy rewrites.

It is off by default and enabled per deployment:

```text
DBBASIC_ENABLE_SITE_ROUTES=true
```

## Resolution Order

Site routing runs only after every built-in route family has declined the
path, so reserved surfaces (`/objects`, `/admin`, `/api`, `/identity`,
`/login`, `/health`, `/collections`, `/schemas`, `/events`, `/packages`,
`/daemon`, `/permissions`, `/logout`, `/signup`, `/verify`, `/reset`,
`/reset/confirm`) can never be shadowed by a site page.

For everything else:

1. **Convention.** `/` maps to `site_home`, `/about` to `site_about`,
   `/docs/install` to `site_docs_install`. Hyphens become underscores
   (`/getting-started` → `site_getting_started`). Creating a page object
   creates its URL — the filesystem-routing feel of the original prototype,
   kept because it makes the common case zero-config.
2. **The `site_routes` collection.** Records with `pattern`, `object_id`, and
   optional `priority` handle what conventions cannot express:

   ```text
   id  pattern                        object_id      priority
   r1  /articles/{article_id:uuid}    articles_view  10
   r2  /blog/{slug}                   blog_post      20
   ```

   Pattern segments are literal text, `{name}` (any single segment), or
   `{name:uuid}` (segment must be UUID-shaped — the common case for record
   ids, which are UUIDv4 by default). Captured params are merged into the
   object's request payload, so `articles_view` reads
   `request["article_id"]`. Lower `priority` wins; ties go to the pattern
   with more literal segments.
3. **`site_404`.** If nothing resolves and a `site_404` object exists, it
   runs with the missed `path` in its payload and should return
   `status_code: 404`. Without it, the plain JSON 404 stays.

## Design Decisions

These choices came out of comparing the original prototype's pure filesystem
router, the route-table-in-object-state design from the early dbbasic.com
plan, and what the public server has grown since:

- **Routing only maps URLs; authorization stays in the permission policy.**
  The resolved object executes through the normal execution path, so
  enforcement, audit entries, execution logs, timeouts, concurrency limits,
  and correlation ids all apply. Publishing a page is two audited steps:
  create the object, grant `execute` to `public` (or whichever principal).
  A file appearing on disk never silently becomes public under enforcement.
  Every routed method runs the object's method of the same name, and the
  permission it needs follows the HTTP method: `GET` and `POST` need
  `execute`, `PUT` needs `update`, `DELETE` needs `delete`. A routed `PUT`
  never writes the object's source; only `PUT /objects/{id}?source=true`
  does, and that needs `source`. So an app whose form saves with `PUT`
  through a route must grant its users `update`, not only `execute`.
  A user object (`u_<id>_<name>`) behind a route answers each caller
  exactly what `/objects/{id}` does: its owner and the operator run it, a
  user the owner [shared it with](user-object-sharing.md) runs the methods
  the share names, everyone else gets `404`. A `site_routes` / `site_hosts`
  record naming an object its writer could not run through `/objects/{id}`
  is refused (`403`, `"field"` names the column), and so is one naming a
  user object its writer does not own: a share lets a user call the object,
  not put it on a URL. A user object answering anyone but its owner through
  a route is sent with `content-security-policy: sandbox`, sets no cookie
  and is told none of the visitor's cookies
  -- see [http-api-contract.md "User objects"](http-api-contract.md#user-objects-non-admin-callers).
- **The route table lives in records, not object state.** Records give the
  table schema validation, change history, rollback, Scroll editing, and MCP
  tools for free. Editing the sitemap is a data change with an audit trail.
- **Convention for the 90%, data for the 10%.** Plain pages need no table
  entry. The table exists for parameterized routes, renames, and pointing
  multiple URLs at one object.
- **TLS and static assets stay in the reverse proxy.** Caddy terminates TLS
  and should serve `/static/*` from disk with cache headers; site routing
  replaces per-page rewrites with one catch-all proxy block.

## Deployment

With site routing enabled, the Caddy shape becomes: explicit handles for the
reserved admin/API surfaces you want public, a `/static/*` file server, and a
catch-all `reverse_proxy` instead of a catch-all 404. Under permission
enforcement, unrouted or unauthorized paths still return controlled 403/404
responses from the server.

## Multiple Domains

One object server can serve many websites. The `site_hosts` collection maps
request hosts to object prefixes:

```text
id  host         prefix  home_object  not_found_object
h1  dbbasic.com  db
h2  q9.is        q9
```

With those records, `/` on dbbasic.com serves `db_home` and `/pricing`
serves `db_pricing`, while `/` on q9.is serves `q9_home` — same server, same
data directory, fully separate page namespaces. `home_object` and
`not_found_object` default to `{prefix}_home` and `{prefix}_404` (falling
back to the generic `site_404`). Hosts without a record keep the default
`site_*` behavior, so single-site deployments need no configuration.
`site_routes` pattern records take an optional `host` column; host-specific
rows only match their domain and beat host-agnostic rows.

Pointing a new domain at the server is then:

1. DNS: point the domain's A record at the VM.
2. Caddy: add a site block for it and reload — Caddy only answers (and only
   fetches certificates) for hostnames it has a block for, and DNS must
   already point at the VM for the certificate challenge to succeed. With
   the `public_site` snippet defined once at the top of the Caddyfile, each
   new domain is three lines:

   ```caddyfile
   (public_site) {
       handle /login { reverse_proxy 127.0.0.1:8001 }
       handle /logout { reverse_proxy 127.0.0.1:8001 }
       handle_path /static/* {
           root * /var/lib/dbbasic-static/{args[0]}
           file_server
           header Cache-Control "public, max-age=3600"
       }
       handle { reverse_proxy 127.0.0.1:8001 }
   }

   newsite.example {
       import public_site newsite
   }
   ```

   Public domains expose only the site surface; keep the admin/API/MCP
   handles only on the operations domain, so public sites never route to
   the operator surface at all.
3. Add the `site_hosts` record and create `{prefix}_home` — the site is live.

Identity, sessions, records, policy, and audit are shared across domains:
one operator account works everywhere, and browsers scope session cookies
per domain automatically. Domains that must not share those belong on their
own server instance instead (one process per trust boundary).

## Static Assets

Site CSS, JavaScript, images, and fonts are served by the reverse proxy from
a plain directory — never through object execution — so they get file-server
performance, gzip, and cache headers:

```caddyfile
handle_path /static/* {
    root * /var/lib/dbbasic-static
    file_server
    header Cache-Control "public, max-age=3600"
}
```

Pages reference them normally (`<link href="/static/site.css">`). The
directory is deploy-time content owned by the service user; treat it like
object source (versioned in the site package), not like runtime data.
User-uploaded files are different: keep those in the object file APIs so they
inherit permissions, audit, and backups.

## Writing Site Pages

Site pages are normal objects (see [`object-authoring.md`](object-authoring.md)): return a dict for
JSON, a `content_type`/`body` dict for HTML, use `request["_identity"]` for
per-user rendering, and handle `POST` for forms — browser form posts arrive
as parsed fields with the session cookie applied. Ship a site as a package
([`package-authoring.md`](package-authoring.md)) so it installs with its schema, seed records, and
route table rows in one reviewed unit.
