"""/list (screenshot to listing), /orders and /accounts."""
import asyncio, base64, difflib, io, json, logging, os, re
from pathlib import Path

import aiohttp
import discord
from discord import app_commands, ui
from PIL import Image, ImageDraw

import bot as core

log = logging.getLogger("listing")
OFFERS = "/api/v1/item-management/me/offers"
CATALOG = "/api/library/259/CustomItem"
AI_KEY = os.getenv("GEMINI_API_KEY")
AI_MODEL = os.getenv("AI_MODEL", "gemini-3.8-flash")
BACKUP_MODEL = os.getenv("AI_BACKUP_MODEL", "gemini-3.5-flash-lite")
FEE_PERCENT = float(os.getenv("FEE_PERCENT", "21"))  # Eldorado fee plus exchange
DESCRIPTION = os.getenv("LIST_DESCRIPTION", "Fast automatic delivery. Message me with any questions.")
# ACCOUNTS=main:link-id,alt:link-id  (get the IDs with /accounts)
ACCOUNTS = dict(p.strip().split(":", 1) for p in os.getenv("ACCOUNTS", "").split(",") if ":" in p)
SOLD_FILE = core.STATE_FILE.with_name("offer_accounts.json")


ACCOUNTS_FILE = core.STATE_FILE.with_name("accounts.json")
try:
    ACCOUNTS.update(json.loads(ACCOUNTS_FILE.read_text()))
except (OSError, ValueError):
    pass


def remember_account(username, link):
    ACCOUNTS[username] = link
    ACCOUNTS_FILE.write_text(json.dumps(ACCOUNTS))


async def find_links(api):
    """Delivery account IDs used by current listings, each with one example title."""
    data = await api.request("GET", OFFERS + "?gameId=259&category=CustomItem&pageSize=50&pageIndex=1")
    found = {}
    for offer in data["results"]:
        price = core.money(offer.get("pricePerUnit")) or ""
        example = f"{(offer.get('offerTitle') or 'listing')[:60]} ({price})"
        for link in offer.get("robloxAccountLinkIds") or [offer.get("robloxAccountLinkId")]:
            if link:
                found.setdefault(link, []).append(example)
    return {link: f"{len(t)} listings: " + " / ".join(t[:3]) for link, t in found.items()}


def account_for(offer_id):
    try:
        return json.loads(SOLD_FILE.read_text()).get(str(offer_id))
    except (OSError, ValueError):
        return None


async def load_catalog(api):
    library = await api.request("GET", CATALOG)
    attrs = {a["id"]: a for a in await api.request("GET", CATALOG + "/attributes/offers?locale=EN")}

    def leaves(nodes):
        for n in nodes:
            if not n.get("isHidden"):
                kids = n.get("childTradeEnvironments")
                yield from leaves(kids) if kids else [(n["value"], n["id"])]

    def options(key):
        return {o["name"]: o["id"] for o in attrs[key]["selectValues"]}

    return {"items": dict(leaves(library["tradeEnvironments"])),
            "mutation": options("steal-a-brainrot-mutations"),
            "traits": options("sab-traits-multi"),
            "range": options("steal-a-brainrot-ms")}


def match(value, choices, label):
    lookup = {name.lower(): name for name in choices}
    if value.strip().lower() in lookup:
        return lookup[value.strip().lower()]
    close = difflib.get_close_matches(value.lower(), lookup, n=3, cutoff=0.5)
    hint = ", ".join(lookup[c] for c in close) or "check the spelling"
    raise ValueError(f"Unknown {label} “{value}”. Try: {hint}")


def parse_income(text):
    m = re.fullmatch(r"\$?\s*([\d.]+)\s*([KMB])(?:/S)?", str(text).strip().upper())
    if not m:
        raise ValueError("Write income like 1.8B/s or 450M/s")
    return round(float(m[1]) * {"K": 1e3, "M": 1e6, "B": 1e9}[m[2]])


def income_range(value, ranges):
    """Picks the Eldorado M/s bracket, reading labels such as '100-249 M/s' or '1+ B/s'."""
    best, best_low = None, -1
    for name, option_id in ranges.items():
        numbers = re.findall(r"([\d.]+)\s*([KMB])?", name.upper())
        if not numbers:
            continue
        suffix = re.search(r"([KMB])\s*/\s*S", name.upper())
        unit = next((u for _, u in numbers if u), suffix[1] if suffix else "M")
        low = float(numbers[0][0]) * {"K": 1e3, "M": 1e6, "B": 1e9}[numbers[0][1] or unit]
        if best_low < low <= value:
            best, best_low = option_id, low
    return best


# What each trait looks like on the model (summarised from sabwiki.com/traits).
LOOKS = (
    "Comet-struck: yellow and blue sparks streaming across the body. Explosive: small orange explosion bursts all around. "
    "Fire: body is burning with flames. Fireworks: multicolour star bursts. Galactic: deep purple space aura. "
    "Glitched: distorted glitch artifacts. Disco: pulsing neon glow. Snowy: snowflakes on the surface. "
    "Wet: water drops splashing. Nyan: rainbow trail. Matteo Hat: bowler hat. Sombrero: big Mexican hat. "
    "Taco: taco on the head. UFO: tiny flying saucer above the head. 10B: large text '10B' above it "
    "(NOT the green $10B price under the income)."
)
_sheet = None


async def icon_sheet(session):
    """One labelled picture of every trait icon on SabWiki, used as a reference. None if unavailable."""
    global _sheet
    if _sheet:
        return _sheet
    try:
        agent = {"User-Agent": "Mozilla/5.0"}
        async with session.get("https://sabwiki.com/traits/", headers=agent) as r:
            page = await r.text()
        icons = {}
        for slug, inner in re.findall(r'<a[^>]+href="(?:https://sabwiki\.com)?/traits/([\w-]+)/"[^>]*>(.*?)</a>', page, re.S):
            src = re.search(r'(?:data-src|src)="(https://[^"]+\.(?:png|jpe?g|webp))', inner)
            if src:
                icons[slug] = src[1]
        limit = asyncio.Semaphore(6)

        async def fetch(slug, url):
            async with limit, session.get(url, headers=agent) as r:
                icon = Image.open(io.BytesIO(await r.read())).convert("RGBA")
                icon.thumbnail((96, 96))
                return slug, icon

        got = [x for x in await asyncio.gather(*(fetch(*i) for i in icons.items()), return_exceptions=True)
               if isinstance(x, tuple)]
        log.info("Loaded %s trait icons", len(got))
        if not got:
            return None
        sheet = Image.new("RGB", (8 * 120, ((len(got) + 7) // 8) * 120), (60, 60, 60))
        draw = ImageDraw.Draw(sheet)
        for i, (slug, icon) in enumerate(got):
            x, y = (i % 8) * 120, (i // 8) * 120
            sheet.paste(icon, (x + 12, y + 4), icon)
            draw.text((x + 4, y + 104), slug, fill="white")
        _sheet = to_part_data(sheet)
    except Exception:
        log.exception("Could not load trait icons")
    return _sheet


def to_part_data(image):
    out = io.BytesIO()
    image.convert("RGB").save(out, "JPEG", quality=92)
    return out.getvalue()


def picture(data, mime="image/jpeg"):
    return {"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode()}}


def zoom(data, box):
    """Crops to the front item (box is ymin, xmin, ymax, xmax on a 0-1000 scale) and enlarges it."""
    image = Image.open(io.BytesIO(data)).convert("RGB")
    w, h = image.size
    top, left, bottom, right = box
    crop = image.crop((max(0, left - 30) * w // 1000, max(0, top - 60) * h // 1000,
                       min(1000, right + 30) * w // 1000, min(1000, bottom + 20) * h // 1000))
    scale = 1200 / max(crop.size)
    return to_part_data(crop.resize((int(crop.width * scale), int(crop.height * scale)), Image.LANCZOS))


async def ask_gemini(session, parts):
    body = {"contents": [{"parts": parts}], "generationConfig": {"response_mime_type": "application/json"}}
    status = None
    for model, wait in ((AI_MODEL, 0), (AI_MODEL, 3), (BACKUP_MODEL, 0), (BACKUP_MODEL, 5)):
        await asyncio.sleep(wait)
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            async with session.post(url, json=body, headers={"x-goog-api-key": AI_KEY},
                                    timeout=aiohttp.ClientTimeout(total=30)) as r:
                status = r.status
                if status == 200:
                    reply = await r.json()
                    out = reply.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                    found = re.search(r"\{.*\}", "".join(p.get("text", "") for p in out), re.S)
                    return json.loads(found[0]) if found else {}
                if status not in (429, 500, 503):
                    raise ValueError(f"Picture reading failed (HTTP {status}): {(await r.text())[:300]}")
        except (asyncio.TimeoutError, aiohttp.ClientError) as e:
            status = type(e).__name__
        log.warning("Gemini %s: %s", model, status)
    raise ValueError(f"Gemini is busy or at its limit ({status}). Try again soon, "
                     "or run /list with name, income, mutation and traits filled in.")


async def read_picture(session, data, mime, catalog):
    names = list(catalog["traits"])
    first = await ask_gemini(session, [{"text":
        "Steal a Brainrot screenshot. Look only at the front, centered item. Reply with JSON: "
        '{"name": str, "mutation": str or null, "income": str like "1.8B/s", "traits": [str], '
        '"box": [ymin, xmin, ymax, xmax] on 0-1000 covering its icon row, label and whole body}. '
        "Mutation only if written on its label, never from colors. The green $ amount is the price. "
        "Labels of neighbouring items often overlap the front label. Never merge their text into the name. "
        "The name must be copied exactly from the brainrot list; the same item is often repeated beside it. "
        f"Brainrots: {list(catalog['items'])}. "
        f"Mutations: {list(catalog['mutation'])}. Traits: {names}."}, picture(data, mime)])
    try:
        parts = [{"text":
            "Find the traits of the ONE front item. Picture 1 is a zoom of it. Traits show as small icons in a row "
            "above its name, and as hats, objects or effects on its body. Count the icons in the row and identify "
            "each one, then check the body and effects. Ignore neighbouring items and the mutation colour. "
            f"Appearance guide: {LOOKS} Allowed names: {names}. "
            'Reply with JSON: {"traits": [str]}. Leave out anything you cannot see.'},
            picture(zoom(data, first["box"]))]
        if sheet := await icon_sheet(session):
            parts += [{"text": "Picture 2 is a reference sheet of trait icons with their names."}, picture(sheet)]
        first["traits"] = (await ask_gemini(session, parts)).get("traits", first.get("traits"))
    except Exception:
        log.exception("Zoomed trait check failed, keeping the first reading")
    # Fix near-misses such as "arama and Madundung" from overlapping labels.
    real = {n.lower(): n for n in catalog["items"]}
    close = difflib.get_close_matches(str(first.get("name") or "").lower(), real, n=1, cutoff=0.7)
    if close:
        first["name"] = real[close[0]]
    # Map spellings such as Comet-struck to Eldorado's, and drop anything Eldorado doesn't list.
    flat = lambda t: re.sub(r"[^a-z0-9:]", "", str(t).lower())
    known = {flat(n): n for n in names}
    first["traits"] = list(dict.fromkeys(known[flat(t)] for t in first.get("traits") or [] if flat(t) in known))
    return first


def build(draft, catalog):
    """Validates the draft against Eldorado's lists. Returns (title, payload without image)."""
    name = match(draft["name"], catalog["items"], "brainrot")
    traits = [match(t, catalog["traits"], "trait") for t in draft["traits"]]
    wanted = str(draft["mutation"] or "").strip()
    plain = next((m for m in catalog["mutation"] if m.lower() in ("none", "normal", "default")), None)
    if wanted.lower() in ("", "none", "null"):
        mutation = plain  # Eldorado's own "no mutation" option, if it has one
    else:
        mutation = match(wanted, catalog["mutation"], "mutation")
    income = parse_income(draft["income"])
    draft.update(name=name, traits=traits, mutation=mutation)

    attrs = []
    def select(key, values):
        attrs.append({"id": key, "type": "Select", "values": values})
    if mutation:
        select("steal-a-brainrot-mutations", [catalog["mutation"][mutation]])
    if traits:
        select("sab-traits-multi", [catalog["traits"][t] for t in traits])
    if bracket := income_range(income, catalog["range"]):
        select("steal-a-brainrot-ms", [bracket])
    attrs.append({"id": "steal-a-brainrot-ms-numeric", "type": "Numeric", "value": income})

    shown = draft["income"].upper().replace("/S", "/s").lstrip("$")
    shown = shown if shown.endswith("/s") else shown + "/s"
    title = " ".join(filter(None, [mutation if mutation != plain else None, name]))
    title += f" | ${shown}" + (f" | {', '.join(traits)}" if traits else "")
    account = draft["account"]
    payload = {
        "details": {
            "offerTitle": title[:160], "description": DESCRIPTION,
            "guaranteedDeliveryTime": "Automated" if account else "Minute20",
            "pricing": {"quantity": draft["quantity"], "minQuantity": 1,
                        "pricePerUnit": {"amount": draft["price"], "currency": "USD"},
                        "volumeDiscounts": []},
        },
        "augmentedGame": {"gameId": "259", "category": "CustomItem",
                          "tradeEnvironmentId": catalog["items"][name], "offerAttributes": attrs},
    }
    if account:
        payload["robloxAccountLinkIds"] = [ACCOUNTS[account]]
    return title[:160], payload


def to_jpeg(photo):
    """Re-saves any picture as a real JPEG, whatever its file type claims to be."""
    out = io.BytesIO()
    Image.open(io.BytesIO(photo[0])).convert("RGB").save(out, "JPEG", quality=92)
    return out.getvalue(), "image/jpeg"


def image_object(reply):
    """Turns the upload reply {"localPaths": [small, large, original]} into Eldorado's image fields."""
    paths = (reply or {}).get("localPaths") or []
    if len(paths) < 3:
        raise ValueError(f"Unexpected picture upload reply: {str(reply)[:300]}")
    names = (p.removeprefix("/offerimages/") for p in paths[:3])
    return dict(zip(("smallImage", "largeImage", "originalSizeImage"), names))


class Edit(ui.Modal, title="Edit listing"):
    def __init__(self, confirm):
        super().__init__()
        self.confirm, d = confirm, confirm.draft
        values = {"name": d["name"], "mutation": d["mutation"] or "",
                  "traits": ", ".join(d["traits"]), "income": d["income"], "price": str(d["price"])}
        self.fields = {k: ui.TextInput(label=k.title(), default=v, required=k not in ("mutation", "traits"))
                       for k, v in values.items()}
        for field in self.fields.values():
            self.add_item(field)

    async def on_submit(self, interaction):
        d = dict(self.confirm.draft)
        v = {k: f.value.strip() for k, f in self.fields.items()}
        try:
            d.update(name=v["name"], mutation=v["mutation"], income=v["income"], price=float(v["price"]),
                     traits=[t.strip() for t in v["traits"].split(",") if t.strip()])
            if not d["price"] > 0:
                raise ValueError("Price must be above 0")
            view = Confirm(self.confirm.api, self.confirm.catalog, d, self.confirm.photo)
        except ValueError as e:
            await interaction.response.send_message(str(e), ephemeral=True)
            return
        self.confirm.stop()
        await interaction.response.edit_message(view=view)


class Confirm(ui.LayoutView):
    def __init__(self, api, catalog, draft, photo):
        super().__init__(timeout=900)
        self.api, self.catalog, self.draft, self.photo, self.busy = api, catalog, draft, photo, False
        self.title, self.payload = build(draft, catalog)
        box = ui.Container(accent_colour=0x3498DB)
        box.add_item(ui.TextDisplay(f"-# Confirm listing\n## {core.clean(self.title)}"))
        box.add_item(ui.MediaGallery(discord.MediaGalleryItem("attachment://item.png")))
        box.add_item(ui.Separator())
        box.add_item(ui.TextDisplay(core.lines(
            ("Brainrot", draft["name"]), ("Mutation", draft["mutation"] or "None"),
            ("Traits", ", ".join(draft["traits"]) or "None"), ("Income", draft["income"]),
            ("Price", f"${draft['price']:,.2f}"),
            ("You get", f"${draft['price'] * (1 - FEE_PERCENT / 100):,.2f} each, after {FEE_PERCENT:g}% fees"), ("Quantity", draft["quantity"]),
            ("Delivery", f"Automatic from {draft['account']}" if draft["account"] else "Manual, 20 minutes"))))
        names = sorted(catalog["traits"])
        for start in range(0, min(len(names), 75), 25):
            chunk = names[start:start + 25]
            menu = ui.Select(placeholder=f"Traits {chunk[0]} to {chunk[-1]}"[:150], min_values=0,
                             max_values=len(chunk), options=[
                                 discord.SelectOption(label=n, default=n in draft["traits"]) for n in chunk])
            menu.callback = self.picker(menu, chunk)
            menu_row = ui.ActionRow()
            menu_row.add_item(menu)
            box.add_item(menu_row)
        row = ui.ActionRow()
        for label, style, action in (("Post", discord.ButtonStyle.success, self.post),
                                     ("Edit", discord.ButtonStyle.secondary, self.edit),
                                     ("Cancel", discord.ButtonStyle.danger, self.cancel)):
            button = ui.Button(label=label, style=style)
            button.callback = action
            row.add_item(button)
        box.add_item(row)
        self.add_item(box)

    def picker(self, menu, chunk):
        async def changed(interaction):
            d = dict(self.draft)
            d["traits"] = [t for t in d["traits"] if t not in chunk] + menu.values
            view = Confirm(self.api, self.catalog, d, self.photo)
            self.stop()
            await interaction.response.edit_message(view=view)
        return changed

    async def interaction_check(self, interaction):
        return interaction.user.id == core.OWNER_ID and not self.busy

    async def edit(self, interaction):
        await interaction.response.send_modal(Edit(self))

    async def cancel(self, interaction):
        self.stop()
        await interaction.response.edit_message(view=core.notice(0x95A5A6, "❌ Listing canceled"), attachments=[])

    async def post(self, interaction):
        self.busy = True  # blocks a double click from posting twice
        await interaction.response.defer()
        try:
            image = image_object(await self.api.upload(to_jpeg(self.photo)))
            self.payload["details"]["mainOfferImage"] = image
            self.payload["details"]["offerImages"] = []
            result = await self.api.request("POST", OFFERS, json=self.payload)
        except Exception as e:
            log.exception("Posting failed")
            self.busy = False
            await interaction.followup.send(
                f"Couldn’t post: {str(e)[:900] or type(e).__name__}\nCheck your Eldorado listings before pressing Post again.")
            return
        offer_id = (result or {}).get("id")
        if offer_id and self.draft["account"]:
            try:
                saved = json.loads(SOLD_FILE.read_text()) if SOLD_FILE.exists() else {}
                saved[str(offer_id)] = self.draft["account"]
                SOLD_FILE.write_text(json.dumps(saved))
            except (OSError, ValueError):
                log.exception("Could not save the account")
        self.stop()
        await interaction.edit_original_response(
            view=core.notice(0x57F287, f"### ✅ Posted\n{core.clean(self.title)}"), attachments=[])


def setup(client):
    tree = client.tree
    owner_only = lambda i: i.user.id == core.OWNER_ID

    @tree.command(name="list", description="Create a listing from a screenshot")
    @app_commands.check(owner_only)
    async def list_item(interaction: discord.Interaction, picture: discord.Attachment,
                        price: app_commands.Range[float, 0.01], account: str = None,
                        name: str = None, mutation: str = None, income: str = None,
                        traits: str = None, quantity: app_commands.Range[int, 1] = 1,
                        account_id: str = None):
        await interaction.response.defer()
        try:
            if account:
                account = account.strip()
                known = next((a for a in ACCOUNTS if a.lower() == account.lower()), None)
                if account_id:
                    if account_id not in await find_links(client.api):
                        raise ValueError("Pick account_id from the list.")
                    account = known or account
                    remember_account(account, account_id)
                elif known:
                    account = known
                else:
                    raise ValueError(f"First time using “{account}”: run /list again and also pick account_id. "
                                     "I’ll remember it after that.")
            mime = (picture.content_type or "").split(";")[0]
            if mime not in ("image/png", "image/jpeg", "image/webp") or picture.size > 5_000_000:
                raise ValueError("Send a PNG, JPG or WebP picture under 5 MB.")
            data = await picture.read()
            catalog = await load_catalog(client.api)
            seen = {}
            if AI_KEY:
                try:
                    seen = await read_picture(client.api.session, data, mime, catalog)
                except ValueError:
                    if not (name and income):
                        raise
            draft = {"name": name or seen.get("name"), "income": income or seen.get("income"),
                     "mutation": mutation or seen.get("mutation"), "price": price,
                     "traits": [t.strip() for t in traits.split(",")] if traits else seen.get("traits") or [],
                     "account": account, "quantity": quantity}
            if not draft["name"] or not draft["income"]:
                raise ValueError("I couldn’t read the name or income. Run /list again and fill them in.")
            view = Confirm(client.api, catalog, draft, (data, mime))
            await interaction.followup.send(view=view, file=discord.File(io.BytesIO(data), "item.png"))
        except Exception as e:
            log.exception("/list failed")
            await interaction.followup.send(f"⚠️ {str(e)[:900] or type(e).__name__ + ' while making the preview. Try again.'}")

    @list_item.autocomplete("account")
    async def accounts_list(interaction, current):
        return [app_commands.Choice(name=a, value=a) for a in ACCOUNTS if current.lower() in a.lower()][:25]

    @list_item.autocomplete("account_id")
    async def link_ids(interaction, current):
        if interaction.user.id != core.OWNER_ID:
            return []
        found = await find_links(client.api)
        return [app_commands.Choice(name=f"used by: {title}"[:100], value=link)
                for link, title in found.items() if current.lower() in title.lower()][:25]

    @tree.command(name="orders", description="Your 10 newest orders")
    @app_commands.check(owner_only)
    async def orders(interaction: discord.Interaction):
        await interaction.response.defer()
        rows = []
        for o in (await client.api.recent_orders())[:10]:
            offer = o.get("orderOfferDetails") or {}
            rows.append(f"**{core.clean(offer.get('offerTitle') or o['id'])[:150]}**\n"
                        f"-# {core.state_of(o)} · {core.money(o.get('totalPrice')) or '?'} · "
                        f"{core.stamp(o.get('createdDate')) or ''}")
        await interaction.followup.send(view=core.card(0x3498DB, "## Recent orders", "\n".join(rows[:5]) or "No orders",
                                                       "\n".join(rows[5:])))

    @tree.command(name="accounts", description="Delivery account IDs from your current listings")
    @app_commands.check(owner_only)
    async def accounts(interaction: discord.Interaction):
        await interaction.response.defer()
        found = await find_links(client.api)
        text = "\n\n".join(f"`{link}`\n-# used by: {core.clean(t)}" for link, t in found.items())
        await interaction.followup.send(view=core.card(
            0x3498DB, "## Delivery accounts", text or "None found. Set one listing to automatic on Eldorado first."))
