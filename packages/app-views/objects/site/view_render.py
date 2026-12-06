"""The universal view renderer: one object that draws any `views` record.

Served through a site route like /views/{view_id:uuid}. The browser fetches
the view record with the visitor's own session cookie, so the permission
policy decides visibility (owner + is_public, same as every other record) --
the renderer adds no data path of its own. Each block then re-fetches its
own data the same way, so a public view over a private collection renders
its frame plus an empty/denied block for anonymous visitors: it can never
show what the engine would not otherwise serve.

Blocks are DATA, not code: a closed v1 vocabulary of eight kinds --
list, form, detail, related, thread, count, markdown, reader -- read from
the record's `blocks` JSON and rendered through the existing generators
(window.dbbasicList, window.dbbasicForm, window.dbbasicDetail,
window.dbbasicThread) or small renderers here. An unknown kind, a
malformed block, or invalid blocks JSON never becomes a blank page or raw
markup: it becomes a visible placeholder card, and the rest of the view
still renders.

`reader` ({kind:'reader', url}) is client-side like every other block
here: it POSTs the url to /api/read (object_server's flag-gated,
signed-in-only fetch -- see DBBASIC_ENABLE_READER and object_reader's SSRF
gate) and renders the stripped title/text/links it gets back. A disabled
flag, a signed-out visitor, or a refused/failed fetch all come back as a
normal JSON error body, which renders as the same placeholder card as any
other broken block -- no separate error path needed here.

`detail` (`59-detail-related-spec.md`) renders ONE record, read-only,
composed -- it does not re-derive field layout itself, it mounts
window.dbbasicDetail (served at /detail), which in turn reuses /form's
own field-rendering pipeline in forced-read-only mode
(window.dbbasicForm.readOnly). `related` renders a CHILD collection
filtered by a foreign key back to the record the page's `detail` block is
showing -- it is exactly a 58 filtered read (`{"kind":"list","filters":
{fk_field: match}}`), compiled here to a plain window.dbbasicList mount
with a `where` option (see list.py); no bespoke fetch. `thread` is sugar
over 22's comment widget (window.dbbasicThread) for the one shape
`related`'s single `fk_field` cannot express: `thread_comments`'
polymorphic `parent_collection`/`parent_id` pair. All three lean on
`$record_id`, a template token (mirroring `22`'s `$user_id` permission
row-filter convention) that resolves at render time to the id captured by
this view's own parameterized route -- see resolveRecordId and the
Python GET() below for how that capture is found.

**Scope boundary (per `plan/parity-completion-plan.md`'s document-
modeling rubric):** `related` is for TRUE CHILDREN with independent
identity and lifecycle -- interactions, comments, followers/following,
task<->files. It is NOT for document-composition items (order/invoice
lines): those embed as a JSON array field on the parent (a `line-items`
block, `66-line-items-spec.md`, not this one) and have no `collection` +
`fk_field` of their own for a `related` block to point at.

Two of the block options ask more of the generators than they currently
offer:
  - `list`'s `filters` and `limit` have no equivalent in window.dbbasicList
    (it always fetches its own /collections/{c}/records?limit=500 with no
    filter hook). Blocks that set either fall back to a small client-side
    fetch + filter + sort + slice here instead of pretending the option
    works -- see renderFilteredList. Filter-less, limit-less list blocks
    use the real window.dbbasicList and get its full feature set (search
    box, live edit/delete, row styling) for free. `related` never takes
    this path -- it always compiles to window.dbbasicList's `where` option
    (58's real, server-side filter), never the client-side fallback.

    A list block that needs a STANDING narrowing rather than a one-off
    client-side slice says `where` instead of `filters`, and gets exactly
    what `related` gets: cfg.where, one query param per pair, applied by
    the server after its own permission row filter. The difference is not
    cosmetic. `filters` drops the page into renderFilteredList, which can
    only draw bare rows titled `title || name || id` -- fine for a
    collection that has a title, useless for one that does not, where
    every row reads as a raw id. `where` keeps the real generator, so the
    schema's own list_mode/list_fields table, its filter bar, search,
    sort, the row cap and realtime all still apply, and the operator can
    narrow FURTHER from the filter bar (a picked value layers on top of
    the block's `where` rather than replacing the base scope). This is
    what an index page over one slice of a shared collection needs:
    app-returns' returns bench is every shipment with direction=inbound,
    which is a permanent property of that page and not a filter anybody
    should have to re-pick. Values are literals -- `where` is deliberately
    NOT run through $record_id resolution, because a parent-scoped child
    list is what `related` is for and two spellings of one thing is how
    block vocabularies rot.
  - `form`'s optional `form` key (an alternate form name) has no
    equivalent either -- window.dbbasicForm always renders
    schema.forms.default. Only `record_id` is honored.

The page subscribes to its own view record (dbbasicSubscribe("views", ...))
and reloads on change, so editing a view's blocks re-renders it live --
the same "surface changed, re-render" signal every other live list gets,
with zero new protocol.
"""

# Page-unique layout only; shared component styling comes from /style.
_STYLE = """
.blocks.layout-single { display: grid; gap: var(--gap); }
.blocks.layout-two_column { display: grid; gap: var(--gap); grid-template-columns: 1fr 1fr; }
.blocks.layout-grid { display: grid; gap: var(--gap); grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); }
@media (max-width: 720px) { .blocks.layout-two_column { grid-template-columns: 1fr; } }
.viewblock { min-width: 0; }
.viewblock-error { background: var(--panel); border: 1px solid var(--danger); color: var(--danger);
                    border-radius: var(--radius-md); padding: 0.75rem 1rem; font-size: 0.85rem; }
.blocktitle { margin: 0 0 0.5rem; font-size: 1rem; }
.countcard { background: var(--panel); border: 1px solid var(--line); border-radius: var(--radius-md);
             padding: 1rem; text-align: center; }
.countcard.danger { border-color: var(--danger); color: var(--danger); }
.countnum { font-size: 2.25rem; font-weight: 700; line-height: 1; font-variant-numeric: tabular-nums; }
.countlabel { color: var(--muted); font-size: 0.85rem; margin-top: 0.25rem; }
/* aggregate block: a row of stat cards (sums) + an optional balance badge */
.aggregaterow { display: flex; gap: var(--gap, 0.75rem); flex-wrap: wrap; }
.aggregaterow .countcard { flex: 1 1 8rem; }
/* .detailcard/.detailrow/.detaillabel/.detailvalue: global now, in /style
   (app-theme/objects/site/style.py) -- window.dbbasicForm.readOnly (via
   window.dbbasicDetail) can be mounted outside this page too, so those
   rules moved out of this page-local stylesheet. */
.markdownblock { line-height: 1.6; }
.readertitle { margin: 0 0 0.5rem; font-size: 1.3rem; }
.readertext p { line-height: 1.6; margin: 0 0 0.85rem; }
.readerlinks { background: var(--panel); border: 1px solid var(--line); border-radius: var(--radius-md);
               padding: 0.75rem 1rem 0.75rem 2rem; margin-top: 0.75rem; font-size: 0.9rem; }
.readerlinks li { margin: 0.25rem 0; }
"""

_SCRIPT = r"""
const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const human = (n) => String(n || "").replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
const el = (id) => document.getElementById(id);

const KNOWN_KINDS = ["list", "form", "detail", "related", "thread", "count", "aggregate", "markdown", "reader", "object"];

// "notes" -> "Note", "value_accounts" -> "Value Account". Only used for a
// button label, so a naive de-pluralisation is fine -- a block can always
// pass add_label to say exactly what it wants.
function singular(collection) {
  const words = String(collection || "record").split("_");
  return words.map((w) => {
    const one = w.endsWith("ies") ? w.slice(0, -3) + "y" : (w.endsWith("s") ? w.slice(0, -1) : w);
    return one.charAt(0).toUpperCase() + one.slice(1);
  }).join(" ");
}

function unsupportedCard(msg) {
  return '<div class="viewblock-error">' + esc(msg || "unsupported block") + "</div>";
}

// 59's $record_id template token: a block field may hold the literal
// string "$record_id", resolved here to RECORD_ID -- the id GET() below
// captured from this view's own parameterized route (mirroring 22's
// $user_id permission row-filter convention, at render time instead of
// query time). Anything else (a literal id, e.g. an admin dashboard block
// pinned to one record) passes through unchanged. Returns null when the
// token can't resolve (no RECORD_ID for this render -- zero or multiple
// route captures, or the view was reached without going through its
// registered route) so callers can show the same visible error state
// "target collection missing" already uses, never a runtime crash on an
// empty filter/record id.
function resolveRecordId(value) {
  if (value !== "$record_id") return value || null;
  return RECORD_ID || null;
}

function matchesFilters(record, filters) {
  if (!filters) return true;
  return Object.entries(filters).every(([k, v]) => String(record[k] ?? "") === String(v));
}

// Fallback for list blocks that need filters/limit -- options window.dbbasicList
// does not expose. Fetches the collection itself, filters/sorts/slices
// client-side, and renders plain rows styled with the shared .listrow classes.
// What to show for one row when the block picked no fields. NEVER the id:
// a UUID answers no question a person brings to a list, and "show me my
// notes" rendering seven UUIDs was a real bug on a real iPad -- every
// untitled record fell through `title || name || id` to the id. The
// fallback walks the record for the first human-shaped string instead
// (body, description, whatever the collection calls it), because a note
// IS its body, and an id-shaped or date-shaped value is skipped by SHAPE
// so this needs no per-collection knowledge.
function rowLabel(r) {
  const direct = r.title || r.name || r.label || r.subject;
  if (direct) return String(direct).slice(0, 120);
  const idish = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
  const dateish = /^\d{4}-\d{2}-\d{2}/;
  for (const [key, value] of Object.entries(r)) {
    if (key === "id" || key.endsWith("_id") || key === "owner_id") continue;
    if (typeof value !== "string" || !value.trim()) continue;
    if (idish.test(value.trim()) || dateish.test(value.trim())) continue;
    const text = value.trim().replace(/\s+/g, " ");
    return text.length > 120 ? text.slice(0, 117) + "\u2026" : text;
  }
  return "(untitled)";
}

function renderFilteredList(block, mount) {
  async function load() {
    const res = await fetch("/collections/" + encodeURIComponent(block.collection) + "/records?limit=500",
      {credentials: "same-origin", headers: {accept: "application/json"}});
    if (!res.ok) { mount.innerHTML = unsupportedCard("could not load " + block.collection); return; }
    const body = await res.json();
    let list = (body.records || []).filter((r) => matchesFilters(r, block.filters));
    list = list.slice().sort((a, b) => String(a.created_at || "").localeCompare(String(b.created_at || "")));
    if (!(block.sort === "oldest" || block.sort === "asc")) list.reverse();
    if (block.limit != null) list = list.slice(0, Number(block.limit) || 0);
    mount.innerHTML = list.length
      ? list.map((r) => '<div class="listrow"><div class="body"><div class="rowtitle">'
          + esc(rowLabel(r)) + "</div></div></div>").join("")
      : '<div class="state">Nothing yet.</div>';
  }
  (function sub() {
    if (window.dbbasicSubscribe) window.dbbasicSubscribe(block.collection, load);
    else setTimeout(sub, 400);
  })();
  load();
}

function renderList(block, mount) {
  if (!block.collection) { mount.innerHTML = unsupportedCard("list block needs a collection"); return; }
  const heading = block.title ? '<h3 class="blocktitle">' + esc(block.title) + "</h3>" : "";
  mount.innerHTML = heading + '<div class="listmount"></div>';
  const listMount = mount.querySelector(".listmount");
  const hasFilters = block.filters && Object.keys(block.filters).length;
  const hasLimit = block.limit != null;
  if (hasFilters || hasLimit || !window.dbbasicList) {
    renderFilteredList(block, listMount);
    return;
  }
  const cfg = {mount: listMount};
  // `where`: the block's standing scope, compiled to the SAME server-side
  // filter `related` uses (one field=value param per pair, applied after the
  // permission row filter, so it can only ever narrow what the viewer may
  // already see). Unlike `filters` this keeps the real generator -- table
  // mode, the schema's filter bar, search, sort, realtime -- which is what an
  // index over one slice of a shared collection (inbound shipments) needs.
  // The filter bar layers the operator's picks on top of this base scope.
  if (block.where && typeof block.where === "object" && Object.keys(block.where).length) {
    cfg.where = block.where;
  }
  // `search`/`sort`/`add` turn a bare list into the full working page every
  // collection used to hand-write: a search box, a newest/oldest select, an
  // Add button, and an inline create/edit panel. Sixteen page objects were
  // ~55 lines of identical chrome around exactly this, which is why it now
  // lives in the block instead of in each of them.
  const toolbarBits = [];
  if (block.search) toolbarBits.push('<input class="search grow" data-vsearch placeholder="Search&hellip;" autocomplete="off">');
  if (block.sort) toolbarBits.push('<select data-vsort><option value="newest">Newest</option><option value="oldest">Oldest</option></select>');
  if (toolbarBits.length) {
    const bar = document.createElement("div");
    bar.className = "toolbar";
    bar.innerHTML = toolbarBits.join("");
    mount.insertBefore(bar, listMount);
    if (block.search) cfg.search = bar.querySelector("[data-vsearch]");
    if (block.sort) cfg.sort = bar.querySelector("[data-vsort]");
  }
  // Owner scoping is opt-in per block rather than assumed: a private
  // collection (notes, tasks) lists only the viewer's rows, while a shared
  // one (forum topics) must not. The permission engine is still the actual
  // gate -- this only decides what the page ASKS for.
  if (block.owner_scoped && typeof VIEWER_ID !== "undefined" && VIEWER_ID) cfg.owner = VIEWER_ID;
  if (block.add && window.dbbasicForm) {
    const panel = document.createElement("div");
    panel.className = "formpanel";
    panel.style.display = "none";
    panel.innerHTML = '<h3 class="blocktitle" data-vformtitle></h3><div data-vformmount></div>';
    mount.insertBefore(panel, listMount);
    const addBtn = document.createElement("button");
    addBtn.className = "btn primary";
    addBtn.textContent = block.add_label || ("+ New " + singular(block.collection));
    mount.insertBefore(addBtn, panel);
    const openForm = (record) => {
      panel.querySelector("[data-vformtitle]").textContent =
        (record ? "Edit " : "New ") + singular(block.collection);
      panel.style.display = "block";
      window.dbbasicForm(block.collection, {
        mount: panel.querySelector("[data-vformmount]"),
        record: record || undefined,
        owner: (typeof VIEWER_ID !== "undefined" ? VIEWER_ID : "") || undefined,
        onSaved: () => { panel.style.display = "none"; },
        onCancel: () => { panel.style.display = "none"; },
      });
    };
    addBtn.addEventListener("click", () => openForm(null));
    cfg.onEdit = openForm;
  }
  // A collection without a `title`/`name` field (e.g. a rollup target keyed by
  // path/ip/status) would otherwise render each row as its raw id. `title_field`
  // / `subtitle_field` point the row label at real columns -- so an analytics
  // rollup, or any data-shaped collection, lists meaningfully with zero JS.
  if (block.title_field) {
    const tf = block.title_field;
    cfg.title = (r) => (r[tf] == null || r[tf] === "" ? "(none)" : String(r[tf]));
  }
  if (block.subtitle_field) {
    const sf = block.subtitle_field;
    const lbl = block.subtitle_label ? String(block.subtitle_label) + ": " : "";
    // A blank value draws no line (never a bare "Pinned:"), and a boolean field
    // reads Yes/No; list.py fills cfg.fieldTypes from the schema before rows draw.
    cfg.subtitle = (r) => {
      const v = r[sf];
      if (v == null || String(v).trim() === "") return "";
      const isBool = cfg.fieldTypes && cfg.fieldTypes[sf] === "boolean";
      return lbl + (isBool ? (String(v) === "true" ? "Yes" : "No") : String(v));
    };
  }
  // `href_template` points row titles at the collection's REAL detail page
  // when it differs from the naive /{collection}/{id} default -- fin_journals
  // renders at /journals/{id}, and guessing would 404. `href_field` makes the
  // row title open the value of a field (a bookmarked URL): the row IS the
  // link, so it opens in a new tab and never pretends to be a detail page.
  if (block.href_template) {
    const tpl = String(block.href_template);
    cfg.href = (r) => tpl.replace(/\{(\w+)\}/g, (_, name) => encodeURIComponent(String(r[name] == null ? "" : r[name])));
  } else if (block.href_field) {
    const hf = String(block.href_field);
    cfg.href = (r) => (r[hf] ? String(r[hf]) : "");
  }
  // (dbbasicList already opens any custom href in a new tab -- true of the
  // bespoke pages these blocks replaced, so behaviour is unchanged.)
  // `row_actions: false` -> a read-only list (a log, a report, a rollup target):
  // no per-row edit/delete buttons, and no detail link either (a rollup target
  // has no detail page). Normal data lists keep the owner-based actions and get
  // the default /{collection}/{id} detail link.
  if (block.row_actions === false) { cfg.rowActions = false; cfg.link = false; }
  if (block.link === false) cfg.link = false;
  // `row_limit` overrides the list's default display cap (50); `sort_by`
  // (+ `sort_dir` asc|desc) sorts by a real field -- so a report renders as a
  // bounded top-N (e.g. top IPs by hits, desc) instead of every row.
  if (block.row_limit != null) cfg.limit = block.row_limit;
  if (block.sort_by) cfg.sortBy = {field: block.sort_by, dir: (block.sort_dir === "asc" ? "asc" : "desc")};
  if (block.sort === "oldest" || block.sort === "asc") {
    // dbbasicList's real sort option is a bound <select> element, not a
    // value -- synthesize a hidden one already set to "oldest" so the
    // real option still applies instead of inventing a new one.
    const sel = document.createElement("select");
    sel.style.display = "none";
    sel.innerHTML = '<option value="oldest" selected>oldest</option>';
    mount.appendChild(sel);
    cfg.sort = sel;
  }
  window.dbbasicList(block.collection, cfg);
}

function renderForm(block, mount) {
  if (!block.collection) { mount.innerHTML = unsupportedCard("form block needs a collection"); return; }
  if (!window.dbbasicForm) { mount.innerHTML = unsupportedCard("form generator unavailable"); return; }
  const viewerId = (typeof VIEWER_ID !== "undefined" ? VIEWER_ID : "") || undefined;
  // `fixed`: lock fields to a context value for parent->child compose --
  // {"topic_id": "$record_id"} prefills+hides topic_id to the page's record.
  // Values run through the same $record_id resolution the detail/related
  // blocks use; the generic form renderer (opts.fixed) does the rest.
  const fixed = {};
  if (block.fixed && typeof block.fixed === "object") {
    for (const k in block.fixed) {
      const rv = resolveRecordId(block.fixed[k]);
      if (rv) fixed[k] = rv;
    }
  }
  const base = {mount: mount, owner: viewerId};
  if (Object.keys(fixed).length) base.fixed = fixed;
  // A compose form (no record_id) resets to empty after each save so another
  // child can be posted; a sibling `related` block re-renders on the record
  // event. An edit form (record_id) keeps the default post-save behavior.
  const go = (record) => window.dbbasicForm(block.collection, Object.assign({}, base, {
    record: record,
    onSaved: block.record_id ? undefined : function () { go(null); },
  }));
  if (block.record_id) {
    fetch("/collections/" + encodeURIComponent(block.collection) + "/records/" + encodeURIComponent(block.record_id),
      {credentials: "same-origin", headers: {accept: "application/json"}})
      .then((res) => (res.ok ? res.json() : null))
      .then((body) => go(body && (body.record || body)))
      .catch(() => go(null));
  } else {
    go(null);
  }
}

// 59's detail mode: renders ONE record, read-only, composed -- not a
// second field-renderer. This block is a thin mount wrapper; every
// field-layout/formatting decision lives in window.dbbasicDetail (served
// at /detail), which itself reuses /form's own pipeline
// (window.dbbasicForm.readOnly) in forced-read-only mode.
//
// Owner-aware edit/delete (Stage 6): a block may declare `editable` and/or
// `deletable` (and optionally `delete_redirect`, `owner_field`); the detail
// generator shows Edit/Delete only when the viewer owns the record. VIEWER_ID
// (embedded server-side above) is passed through so the generator can make
// that owner check -- it never widens the underlying permission gate, it only
// decides whether to render the affordances.
function renderDetail(block, mount) {
  if (!block.collection) { mount.innerHTML = unsupportedCard("detail block needs a collection"); return; }
  const recordId = resolveRecordId(block.record_id);
  if (!recordId) { mount.innerHTML = unsupportedCard("detail block needs a record_id"); return; }
  if (!window.dbbasicDetail) { mount.innerHTML = unsupportedCard("detail generator unavailable"); return; }
  const viewerId = (typeof VIEWER_ID !== "undefined" ? VIEWER_ID : "") || null;
  // Detail on top, an auto-comments thread below it (see maybeMountComments).
  mount.innerHTML = '<div class="detailmount"></div><div class="detailcomments"></div>';
  const detailMount = mount.querySelector(".detailmount");
  const commentsMount = mount.querySelector(".detailcomments");
  const load = () => window.dbbasicDetail.mount(detailMount, {
    collection: block.collection,
    record_id: recordId,
    // Owner-editable by DEFAULT (opt out with editable/deletable:false). The
    // detail generator only shows Edit/Delete to the record's owner, so this is
    // safe -- and it fixes the inconsistency where some detail views were
    // converted with editable:true and others weren't. delete_redirect defaults
    // to the collection index.
    editable: block.editable !== false,
    deletable: block.deletable !== false,
    delete_redirect: block.delete_redirect || ("/" + block.collection),
    owner_field: block.owner_field || null,
    viewer_id: viewerId,
  });
  (function sub() {
    if (window.dbbasicSubscribe) window.dbbasicSubscribe(block.collection, load);
    else setTimeout(sub, 400);
  })();
  load();
  maybeMountCapabilities(block.collection, recordId, commentsMount, viewerId);
}

// Capability wiring: a collection's schema declares generic behaviors under
// `capabilities`, and the detail page mounts the matching widget automatically
// -- no per-view block, no per-app table/FK. This is the "declare a capability,
// the platform wires it" layer on top of the display generators. Each mounts
// into its own sub-element under the detail; fails silent when a flag is absent
// or a widget isn't loaded.
async function maybeMountCapabilities(collection, recordId, mount, viewerId) {
  if (!mount) return;
  let schema = null;
  try {
    const res = await fetch("/api/schema/" + encodeURIComponent(collection),
      {credentials: "same-origin", headers: {accept: "application/json"}});
    if (res.ok) schema = (await res.json()).schema;
  } catch (e) { return; }
  const caps = (schema && schema.capabilities) || {};
  const opts = {parent_collection: collection, parent_id: recordId, viewer_id: viewerId || ""};
  // Sharing (owner-only, renders nothing for others), then attachments, then
  // comments -- each in its own div so none clobbers another.
  if (caps.shareable && window.dbbasicShare) {
    const s = document.createElement("div"); mount.appendChild(s);
    window.dbbasicShare.mount(s, opts);
  }
  if (caps.attachments && window.dbbasicAttachments) {
    const a = document.createElement("div"); mount.appendChild(a);
    window.dbbasicAttachments.mount(a, opts);
  }
  if (caps.comments && window.dbbasicThread) {
    const t = document.createElement("div"); mount.appendChild(t);
    window.dbbasicThread.mount(t, opts);
  }
}

// 59's related block: a CHILD collection filtered by a foreign key back
// to the record the page's `detail` block is showing. This compiles
// directly to 58's filtered read -- window.dbbasicList's `where` option
// (list.py), never the client-side renderFilteredList fallback `list`
// itself sometimes needs -- so a related block is always the real,
// server-side, permission-narrowed filter, one query param:
// {fk_field: resolved match}.
function renderRelated(block, mount) {
  if (!block.collection || !block.fk_field) {
    mount.innerHTML = unsupportedCard("related block needs a collection and fk_field");
    return;
  }
  const match = resolveRecordId(block.match);
  if (!match) { mount.innerHTML = unsupportedCard("related block's match did not resolve"); return; }
  if (!window.dbbasicList) { mount.innerHTML = unsupportedCard("list generator unavailable"); return; }
  const heading = block.title ? '<h3 class="blocktitle">' + esc(block.title) + "</h3>" : "";
  mount.innerHTML = heading + '<div class="listmount"></div>';
  const listMount = mount.querySelector(".listmount");
  window.dbbasicList(block.collection, {mount: listMount, where: {[block.fk_field]: match}});
}

// 59's thread block: pure sugar over 22's comment widget for the one
// composition shape `related`'s single fk_field cannot express
// (thread_comments' polymorphic parent_collection/parent_id pair). 22
// still owns every behavior behind window.dbbasicThread (moderation,
// anon mode, realtime, markdown escaping) -- this only resolves
// $record_id and mounts it, the same "widget any page includes and
// mounts explicitly" shape 22's own Surfaces section documents.
function renderThread(block, mount) {
  if (!block.collection) { mount.innerHTML = unsupportedCard("thread block needs a collection"); return; }
  const recordId = resolveRecordId(block.record_id);
  if (!recordId) { mount.innerHTML = unsupportedCard("thread block needs a record_id"); return; }
  if (!window.dbbasicThread) { mount.innerHTML = unsupportedCard("thread widget unavailable"); return; }
  window.dbbasicThread.mount(mount, {parent_collection: block.collection, parent_id: recordId});
}

function renderCount(block, mount) {
  if (!block.collection) { mount.innerHTML = unsupportedCard("count block needs a collection"); return; }
  async function load() {
    const res = await fetch("/collections/" + encodeURIComponent(block.collection) + "/records?limit=500",
      {credentials: "same-origin", headers: {accept: "application/json"}});
    if (!res.ok) { mount.innerHTML = unsupportedCard("could not load " + block.collection); return; }
    const body = await res.json();
    const n = (body.records || []).filter((r) => matchesFilters(r, block.filters)).length;
    const warn = block.warn_over != null && n > Number(block.warn_over);
    mount.innerHTML = '<div class="countcard' + (warn ? " danger" : "") + '"><div class="countnum">' + n
      + '</div><div class="countlabel">' + esc(block.label || block.collection) + "</div></div>";
  }
  (function sub() {
    if (window.dbbasicSubscribe) window.dbbasicSubscribe(block.collection, load);
    else setTimeout(sub, 400);
  })();
  load();
}

// `aggregate` block: sum numeric fields across a set of records -- the
// document-totals shape (a journal's debit/credit balance, an invoice's line
// subtotal) that `related` (which only LISTS rows) and `count` (which only
// COUNTS them) cannot express. Fetches the same 58-shaped record window a
// `related`/`list` block does, filters to the parent by fk_field/match (like
// `related`) or by `filters`, sums each field in `sums`, and renders a stat
// per sum (a `_cents` field is shown in whole units, the same convention
// /form's read-only renderer uses). `balance: [a, b]` adds a Balanced/Not
// badge when two sums must be equal (debits == credits). Read-only + live,
// subscribing to the source like every other block.
function aggLabel(f) { return human(String(f).replace(/_cents$/, "")); }
function aggValue(f, n) { return /_cents$/.test(String(f)) ? (Number(n) / 100).toFixed(2) : String(n); }
function renderAggregate(block, mount) {
  if (!block.collection) { mount.innerHTML = unsupportedCard("aggregate block needs a collection"); return; }
  const sums = Array.isArray(block.sums) ? block.sums.filter((s) => typeof s === "string") : [];
  const fk = block.fk_field;
  const match = resolveRecordId(block.match);
  async function load() {
    const res = await fetch("/collections/" + encodeURIComponent(block.collection) + "/records?limit=500",
      {credentials: "same-origin", headers: {accept: "application/json"}});
    if (!res.ok) { mount.innerHTML = unsupportedCard("could not load " + block.collection); return; }
    let rows = ((await res.json()).records) || [];
    if (fk && match) rows = rows.filter((r) => r[fk] === match);
    else if (block.filters) rows = rows.filter((r) => matchesFilters(r, block.filters));
    const total = {};
    for (const f of sums) total[f] = rows.reduce((a, r) => a + (Number(r[f]) || 0), 0);
    const stats = sums.map((f) =>
      '<div class="countcard"><div class="countnum">' + esc(aggValue(f, total[f]))
      + '</div><div class="countlabel">' + esc(aggLabel(f)) + "</div></div>").join("");
    let badge = "";
    if (Array.isArray(block.balance) && block.balance.length === 2) {
      const ok = (total[block.balance[0]] || 0) === (total[block.balance[1]] || 0);
      badge = '<div class="countcard' + (ok ? "" : " danger") + '"><div class="countnum">' + (ok ? "✓" : "✗")
        + '</div><div class="countlabel">' + (ok ? "Balanced" : "Not balanced") + "</div></div>";
    }
    const title = block.title ? '<h3 class="blocktitle">' + esc(block.title) + "</h3>" : "";
    mount.innerHTML = title + '<div class="aggregaterow">' + (stats + badge || '<div class="state">Nothing to total.</div>') + "</div>";
  }
  (function sub() {
    if (window.dbbasicSubscribe) window.dbbasicSubscribe(block.collection, load);
    else setTimeout(sub, 400);
  })();
  load();
}

// Delegates to the ONE shared renderer at /markdown (window.dbbasicMarkdown,
// see markdown.py) rather than keeping a second copy of the same escape-
// first, safe-subset transform here. Falls back to a bare escape (never
// raw innerHTML of untrusted block text) if a page somehow loads this
// without /markdown -- the page wrapper always includes it (see the
// script tags this file itself emits), but block.text is still untrusted
// content either way, so the fallback stays safe even without the real
// parser.
function renderMarkdown(block, mount) {
  const html = window.dbbasicMarkdown
    ? window.dbbasicMarkdown(block.text)
    : esc(block.text).replace(/\n/g, "<br>");
  mount.innerHTML = '<div class="markdownblock">' + html + "</div>";
}

// Fetch one url through the flag-gated, signed-in-only /api/read and render
// title + paragraphs + a numbered link list. Every failure shape (flag off,
// signed out, SSRF-refused, non-HTML, timeout) comes back as {status:
// "error", error} from the endpoint and renders as the same placeholder
// card -- no separate error UI needed here.
function renderReader(block, mount) {
  if (!block.url) { mount.innerHTML = unsupportedCard("reader block needs a url"); return; }
  mount.innerHTML = '<div class="state">Fetching&hellip;</div>';
  fetch("/api/read", {
    method: "POST",
    credentials: "same-origin",
    headers: {"content-type": "application/json", accept: "application/json"},
    body: JSON.stringify({url: block.url}),
  })
    .then((res) => res.json().then((data) => ({ok: res.ok, data})))
    .then(({ok, data}) => {
      if (!ok || data.status === "error") {
        mount.innerHTML = unsupportedCard(data.error || "could not read page");
        return;
      }
      const paragraphs = String(data.text || "").split("\n\n")
        .filter((p) => p.trim())
        .map((p) => "<p>" + esc(p) + "</p>")
        .join("") || '<p class="state">No readable text.</p>';
      const links = (data.links || [])
        .map((l) => "<li>" + esc(l.n) + ". <a href=\"" + esc(l.href)
          + "\" target=\"_blank\" rel=\"noopener\">" + esc(l.label) + "</a></li>")
        .join("");
      mount.innerHTML = '<h1 class="readertitle">' + esc(data.title || block.url) + "</h1>"
        + '<div class="readertext">' + paragraphs + "</div>"
        + (links ? '<ol class="readerlinks">' + links + "</ol>" : "");
    })
    .catch(() => { mount.innerHTML = unsupportedCard("could not read page"); });
}

const RENDERERS = {list: renderList, form: renderForm, detail: renderDetail, related: renderRelated,
  thread: renderThread, count: renderCount, aggregate: renderAggregate, markdown: renderMarkdown, reader: renderReader};

// The escape hatch that keeps the generated page from being all-or-nothing.
//
// Every generative UI eventually meets something it cannot express, and the
// usual answer is a cliff: the admin/scaffold works until it doesn't, then
// you throw the whole screen away and hand-write it. Here a page is a LIST
// of blocks, so one of them can simply be a hand-written object -- keep the
// generated list, the generated form and the generated detail, and drop a
// bespoke panel in the middle of them.
//
// The object runs through the ordinary execution path, so permissions,
// audit, timeouts and correlation ids all still apply: this widens what a
// page can show, never what a viewer may see.
function renderObject(block, mount) {
  const objectId = block.object_id;
  if (!objectId) { mount.innerHTML = unsupportedCard("object block needs an object_id"); return; }
  const heading = block.title ? '<h3 class="blocktitle">' + esc(block.title) + "</h3>" : "";
  mount.innerHTML = heading + '<div class="objectmount"><div class="state">loading&hellip;</div></div>';
  const target = mount.querySelector(".objectmount");
  const params = new URLSearchParams(block.params && typeof block.params === "object" ? block.params : {});
  const qs = params.toString();
  fetch("/objects/" + encodeURIComponent(objectId) + (qs ? "?" + qs : ""), {
    credentials: "same-origin",
  }).then((r) => {
    if (!r.ok) throw new Error("HTTP " + r.status);
    return r.text();
  }).then((body) => {
    // Objects that return JSON (an action, a report) are shown as data
    // rather than injected as markup -- a block that silently rendered a
    // JSON blob as HTML would be a confusing way to find a wiring mistake.
    const text = String(body || "");
    if (text.trim().startsWith("{") || text.trim().startsWith("[")) {
      target.innerHTML = "<pre>" + esc(text.slice(0, 4000)) + "</pre>";
    } else {
      target.innerHTML = text;
    }
  }).catch((err) => {
    target.innerHTML = unsupportedCard("object " + esc(objectId) + " did not render (" + esc(String(err.message || err)) + ")");
  });
}

function renderBlocks(view) {
  const container = el("blocks");
  container.className = "blocks layout-" + esc(view.layout || "single");
  let blocks;
  try {
    blocks = JSON.parse(view.blocks || "[]");
    if (!Array.isArray(blocks)) throw new Error("blocks must be a JSON array");
  } catch (e) {
    container.innerHTML = unsupportedCard("Invalid blocks JSON");
    return;
  }
  if (!blocks.length) { container.innerHTML = '<div class="state">This view has no blocks yet.</div>'; return; }
  container.innerHTML = "";
  blocks.forEach((block) => {
    const wrap = document.createElement("div");
    wrap.className = "viewblock";
    container.appendChild(wrap);
    if (!block || typeof block !== "object" || KNOWN_KINDS.indexOf(block.kind) === -1) {
      wrap.innerHTML = unsupportedCard("Unsupported block kind" + (block && block.kind ? ": " + esc(block.kind) : ""));
      return;
    }
    try {
      RENDERERS[block.kind](block, wrap);
    } catch (e) {
      wrap.innerHTML = unsupportedCard("Invalid block");
    }
  });
}

async function load() {
  const res = await fetch("/collections/views/records/" + VIEW_ID,
    {credentials: "same-origin", headers: {accept: "application/json"}});
  if (!res.ok) {
    el("blocks").innerHTML = VIEWER_ID
      ? '<p class="hint">This view does not exist or is not shared with you.</p>'
      : '<p class="hint"><a href="/login?next=/views/' + VIEW_ID + '">Sign in</a> to view this page.</p>';
    return;
  }
  const body = await res.json();
  const view = body.record || body;
  document.title = view.title || "View";
  el("viewtitle").textContent = view.title || "View";
  renderBlocks(view);
}
load();

// Realtime: re-render when this view record changes (edited in another
// tab, by another user, or by an agent) -- the "surface changed" signal
// falls out of existing realtime with zero new protocol.
(function () {
  let _lt = null;
  const reload = () => { clearTimeout(_lt); _lt = setTimeout(load, 150); };
  (function wait() {
    if (window.dbbasicSubscribe) window.dbbasicSubscribe("views", reload);
    else setTimeout(wait, 300);
  })();
})();
"""


import os
import re

import object_access
import object_records
import object_site_routes

_RECORD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_DATA_DIR_ENV = "DBBASIC_DATA_DIR"

# Request keys that are never a route capture, whatever a package's route
# pattern happens to name its one param -- see _resolve_view_and_record.
_RESERVED_REQUEST_KEYS = {"_identity", "embed", "view_id", "_path"}


def _data_dir():
    # Mirrors app-catalog's stock.py: standalone, reads the env var
    # object_server.py sets for every execution rather than depending on
    # it directly.
    return os.environ.get(_DATA_DIR_ENV, object_records.DEFAULT_DATA_DIR)


def _views_records(base_dir, *, access):
    try:
        # access: route resolution only: reads each view's route, never returns a view; the browser fetches it through the records API
        return access.fenced("views", object_records.read_collection_records("views", base_dir=base_dir))
    except object_access.MUST_ESCAPE:
        raise
    except (LookupError, OSError, ValueError):
        return []


def _route_capture_name(route):
    """Return the one {name} capture in a views.route pattern, or None.

    Reuses object_site_routes' own pattern parser -- docs/site-routing.md's
    {name}/{name:uuid} syntax, no second pattern language (59's Route-
    Seeding). None covers "no route", "no capture" (a plain path like
    /stuck), and "more than one capture" alike: 59 pins $record_id
    resolution to routes with EXACTLY one capture, so none of those three
    cases can ever supply a record id -- same degrade, no need to tell
    them apart here.
    """
    if not route:
        return None
    parsed = object_site_routes._parse_pattern(route)
    if not parsed:
        return None
    params = [name for kind, name, _constraint in parsed if kind == "param"]
    if len(params) != 1:
        return None
    return params[0]


def _resolve_view_and_record(request, base_dir):
    """Return (view_id, record_id) for this request.

    Direct case: request["view_id"] is set -- the plain
    /views/{view_id:uuid} convention (55) a site_routes row maps straight
    to this object. record_id still resolves the same way below (a view
    reached this way carries no captures of its own unless the caller
    also supplied one, e.g. hit directly with an extra query param -- rare
    but harmless, since every read past this point is permission-gated
    the same as any other route).

    Routed-detail case (59): no "view_id" key, but package-seeded routes
    like /contacts/{contact_id:uuid} land a DIFFERENT captured key
    (docs/site-routing.md's request[name] convention). Resolved by
    scanning the (small, one-row-per-collection) `views` collection for
    the record whose own `route` field declares a single capture matching
    one of the keys actually present -- the views record stays the single
    source of truth for which route maps to which view; no second route
    table, no new site_routes column.
    """
    view_id = str(request.get("view_id") or "").strip()
    candidates = {
        key: str(value).strip()
        for key, value in request.items()
        if key not in _RESERVED_REQUEST_KEYS
        and isinstance(value, str)
        and value.strip()
    }

    records = _views_records(
        base_dir, access=object_access.Access(request.get("_identity"), base_dir=base_dir))
    if view_id:
        record_id = ""
        for record in records:
            if record.get("id") == view_id:
                capture = _route_capture_name(record.get("route"))
                if capture and capture in candidates:
                    record_id = candidates[capture]
                break
        return view_id, record_id

    for record in records:
        capture = _route_capture_name(record.get("route"))
        if capture and capture in candidates:
            return str(record.get("id") or ""), candidates[capture]

    # Capture-LESS route (an index/list view like /entities, whose views.route
    # is a plain literal path with no {param}): the request carries no capture
    # to match on, so resolve by the raw matched path against the view's own
    # `route` field. The path (request["_path"], set by object_server for every
    # routed object) stays the single source of truth -- no second route table.
    path = str(request.get("_path") or "").strip()
    if path:
        for record in records:
            route = record.get("route")
            if route and _route_capture_name(route) is None and route == path:
                return str(record.get("id") or ""), ""
    return "", ""


def GET(request):
    base_dir = _data_dir()
    view_id, record_id = _resolve_view_and_record(request, base_dir)
    if view_id and not _RECORD_ID_RE.fullmatch(view_id):
        view_id = ""
        record_id = ""
    if record_id and not _RECORD_ID_RE.fullmatch(record_id):
        record_id = ""
    identity = request.get("_identity", {})
    user_id = identity.get("user_id")
    _logger.info("site_view_render served", view_id=view_id or "missing",
                 record_id=record_id or "none", user_id=user_id or "anonymous")

    if not view_id:
        return {
            "content_type": "text/html; charset=utf-8",
            "body": "<p>View not found.</p>",
            "status": 404,
        }

    who = (
        f"signed in as <strong>{user_id}</strong>"
        if user_id
        else f'<a href="/login?next=/views/{view_id}">sign in</a>'
    )
    # ?embed=1: chromeless rendition for stages/iframes (Talk, shell embeds,
    # someday in-world screens) -- same page, no app bar, no who-row.
    embed = str(request.get("embed") or "").strip() not in ("", "0", "false")
    header_html = (
        f'<header class="app"><h1 id="viewtitle">Loading&hellip;</h1>'
        f'<div class="who">{who}</div></header>'
        if not embed
        else '<h1 id="viewtitle" class="embed-title">Loading&hellip;</h1>'
    )
    nav_html = "" if embed else '<script src="/nav"></script>'
    html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>View</title>
<link rel="stylesheet" href="/style">
<style>{_STYLE}</style>
</head>
<body>
<div class="wrap">
{header_html}
<div class="blocks" id="blocks"><div class="state">loading&hellip;</div></div>
</div>
<script src="/markdown"></script>
<script src="/list"></script>
<script src="/form"></script>
<script src="/detail"></script>
<script src="/thread"></script>
<script src="/attachments"></script>
<script src="/share"></script>
<script>const VIEW_ID = {view_id!r}; const VIEWER_ID = {(user_id or "")!r}; const RECORD_ID = {record_id!r};{_SCRIPT}</script>
{nav_html}
</body>
</html>"""
    return {"content_type": "text/html; charset=utf-8", "body": html}
