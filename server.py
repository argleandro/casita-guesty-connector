"""
casita_guesty_mcp - remote MCP server for Casita Vacation Rentals' Guesty account.

Workers add this as a custom connector in Claude (Settings -> Connectors -> Add custom
connector -> paste the URL). Keys live ONLY here, in the host's environment variables.
Nobody ever pastes credentials in a chat, and the server caches the Guesty token
centrally, so Guesty's 5-tokens-per-day limit stops mattering no matter how many
workers connect.

ENV VARS (set on the hosting platform, never in code):
  GUESTY_CID        Guesty API client id
  GUESTY_CSEC       Guesty API client secret
  CONNECTOR_SECRET  long random string; the connector URL becomes /mcp-<secret>
  PORT              set automatically by Render/Railway; defaults to 8000

Every write tool has a `confirm` flag. confirm=false returns a dry-run preview of the
exact change; the client shows it to the worker, gets a yes, then calls again with
confirm=true. Every write is verified by reading Guesty back; nothing is reported
saved unless it was seen saved.
"""
import json, os, time, threading, urllib.request, urllib.parse, datetime

from mcp.server.fastmcp import FastMCP

OPEN = "https://open-api.guesty.com/v1"
_tok_lock = threading.Lock()
_tok = {"access_token": None, "expires_at": 0}


def _token() -> str:
    with _tok_lock:
        if _tok["expires_at"] > time.time() + 600:
            return _tok["access_token"]
        cid, csec = os.environ.get("GUESTY_CID"), os.environ.get("GUESTY_CSEC")
        if not cid or not csec:
            raise RuntimeError("Server misconfigured: GUESTY_CID / GUESTY_CSEC env vars missing. Tell the operations lead.")
        body = urllib.parse.urlencode({"grant_type": "client_credentials", "scope": "open-api",
                                       "client_id": cid, "client_secret": csec}).encode()
        req = urllib.request.Request("https://open-api.guesty.com/oauth2/token", data=body,
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        t = json.loads(urllib.request.urlopen(req, timeout=60).read())
        _tok.update(access_token=t["access_token"], expires_at=time.time() + t.get("expires_in", 86400))
        return _tok["access_token"]


def call(method: str, url: str, payload=None):
    last = ""
    for attempt in range(4):
        req = urllib.request.Request(url, method=method,
              data=json.dumps(payload).encode() if payload is not None else None,
              headers={"Authorization": f"Bearer {_token()}", "Content-Type": "application/json"})
        try:
            return json.loads(urllib.request.urlopen(req, timeout=90).read() or b"{}")
        except urllib.error.HTTPError as e:
            last = f"{e.code} :: {e.read()[:300].decode(errors='replace')}"
            if e.code == 429:
                time.sleep(15 * (attempt + 1)); continue
            raise RuntimeError(f"Guesty error {last}")
    raise RuntimeError(f"Guesty rate-limited repeatedly: {last}")


def put_retry(url: str, payload) -> None:
    for w in (0, 6, 15, 30, 60):
        if w: time.sleep(w)
        try:
            call("PUT", url, payload); return
        except RuntimeError as e:
            if "CONCURRENCY_CONFLICT" in str(e): continue
            raise
    raise RuntimeError("CONCURRENCY_CONFLICT persisted through 5 attempts; try again in a minute.")


def dig(obj, dotted):
    cur = obj
    for p in dotted.split("."):
        cur = (cur or {}).get(p)
    return cur


def J(x) -> str:
    return json.dumps(x, ensure_ascii=False, default=str)


DRY = "DRY RUN, nothing pushed. Show this to the worker; if they approve, call again with confirm=true."

mcp = FastMCP("casita_guesty_mcp", stateless_http=True)


@mcp.tool(name="guesty_check_connection",
          annotations={"title": "Check Guesty connection", "readOnlyHint": True, "openWorldHint": True})
def guesty_check_connection() -> str:
    """Verify the server can reach Casita's Guesty account. Returns the account name."""
    me = call("GET", f"{OPEN}/accounts/me")
    return J({"connected": True, "account": me.get("name")})


@mcp.tool(name="guesty_find_listings",
          annotations={"title": "Find listings", "readOnlyHint": True, "openWorldHint": True})
def guesty_find_listings(query: str, include_inactive: bool = False, limit: int = 25) -> str:
    """Search listings by nickname/title/city text (e.g. 'HG 114721', 'Casa Victoria').
    Returns id, nickname, title, type (MTL parent / MTL_CHILD unit / SINGLE), active, city.
    Parents (MTL/SINGLE) are what you edit; children are physical units."""
    F = urllib.parse.quote("nickname title active type address.city")
    rows, skip = [], 0
    while True:
        r = call("GET", f"{OPEN}/listings?q={urllib.parse.quote(query)}&limit=100&skip={skip}&fields={F}")
        res = r.get("results", [])
        rows += res
        if len(res) < 100 or len(rows) >= 1200: break
        skip += 100
    if not include_inactive:
        rows = [x for x in rows if x.get("active")]
    out = [{"id": x["_id"], "nickname": x.get("nickname"), "title": x.get("title"),
            "type": x.get("type"), "active": x.get("active"), "city": dig(x, "address.city")} for x in rows]
    return J({"total_matches": len(out), "showing": min(limit, len(out)), "listings": out[:limit]})


@mcp.tool(name="guesty_audit_listing",
          annotations={"title": "Audit listing readiness", "readOnlyHint": True, "openWorldHint": True})
def guesty_audit_listing(listing_id: str) -> str:
    """Full readiness report for one listing: title, structure, bed arrangement, amenities count,
    caption coverage, cleaning fee, check-in/out times, Airbnb publish status, and which
    description sections are empty. Use this for 'is it ready?' questions."""
    l = call("GET", f"{OPEN}/listings/{listing_id}")
    pd = l.get("publicDescription") or {}
    pics = l.get("pictures") or []
    rooms = [{"room": r.get("roomNumber"), "beds": [(b.get("type"), b.get("quantity")) for b in r.get("beds", [])]}
             for r in l.get("listingRooms") or []]
    empty_rooms = [r for r in rooms if not r["beds"]]
    ab = next((i.get("airbnb2") or {} for i in l.get("integrations") or [] if i.get("airbnb2")), {})
    ab_url = next((i.get("externalUrl") for i in l.get("integrations") or [] if i.get("externalUrl")), None)
    return J({
        "nickname": l.get("nickname"), "active": l.get("active"), "title": l.get("title"),
        "structure": {"bedrooms": l.get("bedrooms"), "beds": l.get("beds"),
                      "bathrooms": l.get("bathrooms"), "accommodates": l.get("accommodates")},
        "bed_arrangement": rooms, "empty_rooms_PROBLEM": empty_rooms,
        "amenities_count": len(l.get("amenities") or []),
        "captions": f"{sum(1 for p in pics if (p.get('caption') or '').strip())}/{len(pics)}",
        "cleaning_fee": {"prices": dig(l, "prices.cleaningFee"),
                         "financials": dig(l, "financials.cleaningFee.value.formula"),
                         "multiplier": dig(l, "financials.cleaningFee.multiplier")},
        "check_in": l.get("defaultCheckInTime"), "check_out": l.get("defaultCheckOutTime"),
        "airbnb": {"status": ab.get("status"), "policy": ab.get("cancellationPolicy"), "url": ab_url},
        "empty_description_sections": [k for k in
            ["summary", "space", "access", "interaction", "transit", "notes", "houseRules", "neighborhood"]
            if not (pd.get(k) or "").strip()],
        "tags": l.get("tags")})


@mcp.tool(name="guesty_quote",
          annotations={"title": "Price quote", "readOnlyHint": True, "openWorldHint": True})
def guesty_quote(listing_id: str, nights: int = 1, days_out: int = 45, guests: int = 2) -> str:
    """Real price quote (the only trustworthy source for fees). To prove a cleaning fee is
    per stay, quote 1 night and 3 nights: identical fareCleaning means per stay."""
    d = datetime.date.today() + datetime.timedelta(days=days_out)
    q = call("POST", f"{OPEN}/quotes", {"listingId": listing_id, "checkInDateLocalized": d.isoformat(),
         "checkOutDateLocalized": (d + datetime.timedelta(days=nights)).isoformat(),
         "guestsCount": guests, "source": "manual"})
    m = (((q.get("rates") or {}).get("ratePlans") or [{}])[0].get("money") or {}).get("money") or {}
    return J({"nights": nights, "fareAccommodation": m.get("fareAccommodation"),
              "fareCleaning": m.get("fareCleaning"), "hostPayout": m.get("hostPayout")})


@mcp.tool(name="guesty_set_cleaning_fee",
          annotations={"title": "Set cleaning fee (per stay)", "readOnlyHint": False,
                       "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
def guesty_set_cleaning_fee(listing_id: str, amount: float, confirm: bool = False) -> str:
    """Set a per-stay cleaning fee. With confirm=false returns a dry-run preview (current fee vs
    new) for the worker to approve. With confirm=true pushes BOTH required shapes, verifies by
    read-back, and proves pricing with 1-night and 3-night quotes."""
    l = call("GET", f"{OPEN}/listings/{listing_id}")
    cur = {"prices": dig(l, "prices.cleaningFee"), "financials": dig(l, "financials.cleaningFee.value.formula")}
    if not confirm:
        return J({"dry_run": True, "listing": l.get("nickname"), "current_fee": cur,
                  "new_fee": amount, "note": DRY})
    put_retry(f"{OPEN}/listings/{listing_id}", {"prices": {"cleaningFee": amount},
        "financials": {"cleaningFee": {"value": {"formula": amount, "valueType": "FIXED"},
                                       "multiplier": "PER_STAY"}}})
    time.sleep(10)
    l2 = call("GET", f"{OPEN}/listings/{listing_id}")
    saved = dig(l2, "prices.cleaningFee") == amount and dig(l2, "financials.cleaningFee.value.formula") == amount
    proof = {}
    for n in (1, 3):
        proof[f"{n}n"] = json.loads(guesty_quote(listing_id, nights=n))["fareCleaning"]
    return J({"pushed": True, "verified_saved": saved, "quote_proof": proof,
              "per_stay": proof["1n"] == proof["3n"],
              "warning": None if saved else "Read-back mismatch: Guesty may have discarded the write. Push again."})


@mcp.tool(name="guesty_fix_bed_setup",
          annotations={"title": "Fix bed arrangement", "readOnlyHint": False,
                       "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
def guesty_fix_bed_setup(listing_id: str, rooms_json: str, confirm: bool = False) -> str:
    """Set the rooms-and-beds arrangement (what Airbnb shows and what publish requires).
    rooms_json example: [{"roomNumber":1,"beds":[{"type":"DOUBLE_BED","quantity":2}]}]
    Valid types include KING_BED, QUEEN_BED, DOUBLE_BED, SINGLE_BED, SOFA_BED.
    Verifies twice (10s and 90s) because Guesty background jobs regenerate this field."""
    rooms = json.loads(rooms_json)
    cur = call("GET", f"{OPEN}/listings/{listing_id}").get("listingRooms")
    if not confirm:
        return J({"dry_run": True, "current": cur, "proposed": rooms, "note": DRY})
    put_retry(f"{OPEN}/listings/{listing_id}", {"listingRooms": rooms})
    time.sleep(10)
    c1 = call("GET", f"{OPEN}/listings/{listing_id}").get("listingRooms")
    time.sleep(80)
    c2 = call("GET", f"{OPEN}/listings/{listing_id}").get("listingRooms")
    ok = all(len(r.get("beds", [])) > 0 for r in c2 or []) and len(c2 or []) == len(rooms)
    return J({"pushed": True, "check_10s": c1, "check_90s": c2, "verified_stable": ok,
              "warning": None if ok else "Arrangement drifted or has empty rooms; push again and re-check later."})


@mcp.tool(name="guesty_update_listing_field",
          annotations={"title": "Update one listing field", "readOnlyHint": False,
                       "destructiveHint": True, "idempotentHint": True, "openWorldHint": True})
def guesty_update_listing_field(listing_id: str, field_path: str, value_json: str, confirm: bool = False) -> str:
    """Guarded generic write for ONE field. field_path is dotted, e.g. 'title',
    'publicDescription.notes', 'defaultCheckInTime', 'amenities', 'tags'.
    value_json is the JSON-encoded new value (a plain string must be JSON-quoted).
    Dry run first; on confirm=true pushes only that field and verifies by read-back.
    Casita content rules apply: no em dashes, digits for numbers, bullets use the • character,
    never name the source hotel in guest-facing text."""
    value = json.loads(value_json)
    parts = field_path.split(".")
    cur = dig(call("GET", f"{OPEN}/listings/{listing_id}"), field_path)
    if not confirm:
        return J({"dry_run": True, "field": field_path, "current": cur, "proposed": value, "note": DRY})
    payload = value
    for p in reversed(parts):
        payload = {p: payload}
    put_retry(f"{OPEN}/listings/{listing_id}", payload)
    time.sleep(10)
    got = dig(call("GET", f"{OPEN}/listings/{listing_id}"), field_path)
    ok = got == value
    return J({"pushed": True, "verified_saved": ok, "read_back": got if not ok else "matches",
              "warning": None if ok else "Silent discard detected: re-push this field alone, then verify again."})


@mcp.tool(name="guesty_push_captions",
          annotations={"title": "Push photo captions (merge only)", "readOnlyHint": False,
                       "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
def guesty_push_captions(listing_id: str, captions_json: str, confirm: bool = False) -> str:
    """Add captions to photos WITHOUT touching existing ones. captions_json maps photo index
    (as shown by guesty_list_photos) to caption text, e.g. {"0": "...", "5": "..."}.
    Existing captions are never overwritten."""
    l = call("GET", f"{OPEN}/listings/{listing_id}")
    pics = l.get("pictures") or []
    wanted = {int(k): v for k, v in json.loads(captions_json).items()}
    plan, out = [], []
    for i, p in enumerate(pics):
        cur = (p.get("caption") or "").strip()
        new = wanted.get(i, "")
        if not cur and new:
            plan.append({"index": i, "caption": new})
        out.append({"_id": p["_id"], "original": p.get("original"),
                    "thumbnail": p.get("thumbnail"), "caption": cur or new})
    if not confirm:
        return J({"dry_run": True, "photos": len(pics), "will_add": len(plan),
                  "skipped_already_captioned": len([1 for i, p in enumerate(pics)
                                                    if (p.get("caption") or "").strip() and i in wanted]),
                  "plan": plan[:30], "note": DRY})
    put_retry(f"{OPEN}/listings/{listing_id}", {"pictures": out})
    time.sleep(8)
    live = call("GET", f"{OPEN}/listings/{listing_id}").get("pictures") or []
    have = sum(1 for p in live if (p.get("caption") or "").strip())
    return J({"pushed": True, "captions_live": f"{have}/{len(live)}"})


@mcp.tool(name="guesty_list_photos",
          annotations={"title": "List photos with captions", "readOnlyHint": True, "openWorldHint": True})
def guesty_list_photos(listing_id: str) -> str:
    """List a listing's photos: index, URL, and current caption (empty = needs one)."""
    pics = call("GET", f"{OPEN}/listings/{listing_id}").get("pictures") or []
    return J([{"index": i, "url": p.get("original"), "caption": p.get("caption") or ""}
              for i, p in enumerate(pics)])


@mcp.tool(name="guesty_add_tag_bulk",
          annotations={"title": "Tag all listings of a property", "readOnlyHint": False,
                       "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
def guesty_add_tag_bulk(search_query: str, tag: str, confirm: bool = False) -> str:
    """Add one tag to every listing matching the search (parent and all children), e.g.
    query 'HG 114721', tag 'HG 114721'. Saved replies and automations scope by this tag.
    Existing tags are kept. Reports how many listings carry the tag afterwards."""
    F = urllib.parse.quote("nickname tags")
    rows, skip = [], 0
    while True:
        r = call("GET", f"{OPEN}/listings?q={urllib.parse.quote(search_query)}&limit=100&skip={skip}&fields={F}")
        res = r.get("results", [])
        rows += res
        if len(res) < 100: break
        skip += 100
    todo = [x for x in rows if tag not in (x.get("tags") or [])]
    if not confirm:
        return J({"dry_run": True, "matched": len(rows), "already_tagged": len(rows) - len(todo),
                  "will_tag": len(todo), "note": DRY})
    for x in todo:
        put_retry(f"{OPEN}/listings/{x['_id']}", {"tags": sorted(set((x.get("tags") or []) + [tag]))})
        time.sleep(1.0)
    time.sleep(8)
    rows2, skip = [], 0
    while True:
        r = call("GET", f"{OPEN}/listings?q={urllib.parse.quote(search_query)}&limit=100&skip={skip}&fields={F}")
        res = r.get("results", [])
        rows2 += res
        if len(res) < 100: break
        skip += 100
    tagged = sum(1 for x in rows2 if tag in (x.get("tags") or []))
    return J({"pushed": True, "verified_tagged": f"{tagged}/{len(rows2)}"})


@mcp.tool(name="guesty_push_saved_reply",
          annotations={"title": "Create saved reply", "readOnlyHint": False,
                       "destructiveHint": False, "idempotentHint": False, "openWorldHint": True})
def guesty_push_saved_reply(property_tag: str, name: str, answer: str, confirm: bool = False) -> str:
    """Create one saved reply scoped to a property tag. It is stored as
    '<property_tag> · <name>' (type guest, language en) and only surfaces on listings
    carrying that tag. Check for duplicates first with guesty_list_saved_replies."""
    if not confirm:
        return J({"dry_run": True, "question": f"{property_tag} · {name}",
                  "answer_preview": answer[:200], "scope_tag": property_tag, "note": DRY})
    call("POST", f"{OPEN}/saved-replies", {
        "question": f"{property_tag} · {name}", "answer": answer, "type": "guest", "language": "en",
        "applyWhenHasBooking": True, "applyWhenNoBooking": True,
        "filters": [{"field": "listing.tags", "operator": "$in", "value": [property_tag]}]})
    time.sleep(4)
    hits = json.loads(guesty_list_saved_replies(f"{property_tag} · {name}"))
    return J({"pushed": True, "verified_saved": hits["count"] >= 1})


@mcp.tool(name="guesty_list_saved_replies",
          annotations={"title": "Search saved replies", "readOnlyHint": True, "openWorldHint": True})
def guesty_list_saved_replies(search_text: str) -> str:
    """Search saved replies by text in their name (e.g. 'HG 114721'). Returns count and names."""
    hits, skip = [], 0
    while True:
        r = call("GET", f"{OPEN}/saved-replies?limit=100&skip={skip}")
        res = r.get("results", [])
        hits += [x.get("question") for x in res if search_text.lower() in str(x.get("question", "")).lower()]
        if len(res) < 100: break
        skip += 100
        time.sleep(0.4)
    return J({"count": len(hits), "names": hits[:60]})


@mcp.tool(name="guesty_get_reservations",
          annotations={"title": "Get reservations", "readOnlyHint": True, "openWorldHint": True})
def guesty_get_reservations(listing_query: str, days_back: int = 7, days_forward: int = 60) -> str:
    """Reservations for a property (by listing search text) with check-in inside the window.
    Returns guest name, dates, status, source, confirmation code, payout."""
    F = urllib.parse.quote("nickname")
    ids, skip = {}, 0
    while True:
        r = call("GET", f"{OPEN}/listings?q={urllib.parse.quote(listing_query)}&limit=100&skip={skip}&fields={F}")
        res = r.get("results", [])
        ids.update({x["_id"]: x.get("nickname") for x in res})
        if len(res) < 100: break
        skip += 100
    today = datetime.date.today()
    f = json.dumps([{"field": "checkIn", "operator": "$between",
                     "from": (today - datetime.timedelta(days=days_back)).isoformat(),
                     "to": (today + datetime.timedelta(days=days_forward)).isoformat()}])
    RF = urllib.parse.quote("confirmationCode status createdAt checkIn checkOut nightsCount listingId money.hostPayout source guest.fullName")
    hits, skip = [], 0
    while True:
        r = call("GET", f"{OPEN}/reservations?limit=100&skip={skip}&filters={urllib.parse.quote(f)}&fields={RF}")
        res = r.get("results", [])
        hits += [x for x in res if x.get("listingId") in ids]
        if len(res) < 100: break
        skip += 100
        time.sleep(0.4)
    return J([{"guest": dig(x, "guest.fullName"), "status": x.get("status"),
               "check_in": x.get("checkIn"), "check_out": x.get("checkOut"),
               "unit": ids.get(x.get("listingId")), "source": x.get("source"),
               "code": x.get("confirmationCode"), "payout": dig(x, "money.hostPayout"),
               "reservation_id": x.get("_id")} for x in hits])


@mcp.tool(name="guesty_set_reservation_note",
          annotations={"title": "Set reservation internal note", "readOnlyHint": False,
                       "destructiveHint": True, "idempotentHint": True, "openWorldHint": True})
def guesty_set_reservation_note(reservation_id: str, text: str, confirm: bool = False) -> str:
    """Write the internal note on a reservation (visible to the team in Guesty, not the guest).
    Useful to leave paste-ready guest messages for whoever opens the reservation.
    Replaces the existing note, so read the dry run carefully."""
    cur = call("GET", f"{OPEN}/reservations/{reservation_id}").get("notes")
    if not confirm:
        return J({"dry_run": True, "current_note": cur, "proposed_note": text[:400], "note": DRY})
    call("PUT", f"{OPEN}/reservations/{reservation_id}", {"notes": {"other": text}})
    time.sleep(6)
    r2 = call("GET", f"{OPEN}/reservations/{reservation_id}")
    return J({"pushed": True, "verified_saved": text[:40] in J(r2.get("notes"))})


if __name__ == "__main__":
    secret = os.environ.get("CONNECTOR_SECRET", "").strip()
    mcp.settings.host = "0.0.0.0"
    mcp.settings.port = int(os.environ.get("PORT", "8000"))
    mcp.settings.streamable_http_path = f"/mcp-{secret}" if secret else "/mcp"
    mcp.run(transport="streamable-http")
