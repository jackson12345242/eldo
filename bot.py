"""DMs you on Discord when an Eldorado order arrives or changes state."""
import asyncio
import io
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import aiohttp
import discord
from dotenv import load_dotenv

load_dotenv()

DISCORD_TOKEN = os.environ["DISCORD_TOKEN"]
CLIENT_ID = os.environ["ELDORADO_CLIENT_ID"]
CLIENT_SECRET = os.environ["ELDORADO_CLIENT_SECRET"]
OWNER_ID = int(os.getenv("OWNER_ID", "645395932812279844"))
POLL_SECONDS = max(15, int(os.getenv("POLL_SECONDS", "30")))
STATE_FILE = Path(os.getenv("STATE_FILE", "orders_state.json"))
PREVIEW = os.getenv("PREVIEW", "").lower() == "true"
IMAGE_BASE = os.getenv("IMAGE_BASE", "https://fileserviceusprod.blob.core.windows.net/offerimages/")

BASE = "https://www.eldorado.gg"
TOKEN_PATH = "/api/authentication/seller/token"
ORDERS_PATH = "/api/v1/orders/me/seller/orders"
ORDER_PATH = "/api/v1/orders/me/{}"

FINAL_STATES = {"Completed", "Canceled"}
LABELS = {
    "Paid": ("🛒 Paid, automatic delivery in progress", 0xF1C40F),
    "Delivered": ("📦 Delivered", 0x3498DB),
    "Received": ("✅ Buyer confirmed receipt", 0x2ECC71),
    "Completed": ("✅ Completed", 0x57F287),
    "Disputed": ("⚠️ Disputed", 0xE74C3C),
    "Canceled": ("❌ Canceled", 0x95A5A6),
    "PendingReview": ("🔍 Pending review", 0x9B59B6),
}

log = logging.getLogger("eldorado")


class Eldorado:
    def __init__(self, session: aiohttp.ClientSession):
        self.session = session
        self.token = None
        self.token_time = 0.0

    async def login(self):
        body = {"clientId": CLIENT_ID, "clientSecret": CLIENT_SECRET}
        async with self.session.post(BASE + TOKEN_PATH, json=body) as r:
            if r.status != 200:
                raise RuntimeError(f"Eldorado login failed (HTTP {r.status})")
            data = await r.json(content_type=None)
        for key in ("access_token", "accessToken", "token", "jwt"):
            if data.get(key):
                self.token, self.token_time = data[key], time.monotonic()
                return
        raise RuntimeError(f"No token in login response, fields: {list(data)}")

    async def get(self, path, params=None):
        for attempt in range(2):
            # Tokens last 15 minutes, so refresh at 12.
            if not self.token or time.monotonic() - self.token_time > 720:
                await self.login()
            headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
            async with self.session.get(BASE + path, params=params, headers=headers) as r:
                if r.status == 401 and attempt == 0:
                    self.token = None
                    continue
                if r.status != 200:
                    raise RuntimeError(f"GET {path} returned HTTP {r.status}")
                return await r.json(content_type=None)

    async def request(self, method, path, **kwargs):
        if not self.token or time.monotonic() - self.token_time > 720:
            await self.login()
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json",
                   "swagger": "Swager request"}
        async with self.session.request(method, BASE + path, headers=headers,
                                        allow_redirects=False, **kwargs) as r:
            text = await r.text()
            if r.status >= 300:
                raise RuntimeError(f"Eldorado HTTP {r.status}: {text[:500]}")
            return json.loads(text) if text.strip() else None

    async def upload(self, photo):
        data, mime = photo
        form = aiohttp.FormData()
        form.add_field("image", data, filename="offer." + mime.split("/")[1], content_type=mime)
        return await self.request("POST", "/api/files/me/Offer", data=form)

    async def recent_orders(self):
        data = await self.get(ORDERS_PATH, {
            "displayFilter": "DisplaySellingOrders",
            "orderGroup": "Regular",
            "isAscendingDateOrder": "false",
            "pageSize": "50",
        })
        if isinstance(data, list):
            return data
        for key in ("results", "orders", "items", "data"):
            if isinstance(data.get(key), list):
                return data[key]
        raise RuntimeError(f"Unknown order list format, fields: {list(data)}")


def state_of(order):
    state = order.get("state")
    if isinstance(state, dict):
        state = state.get("state")
    return state or "Unknown"


def parse_time(value):
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except (AttributeError, ValueError):
        return None


def stamp(value):
    """Discord timestamp: shows in the reader's own time zone."""
    t = parse_time(value)
    return f"{discord.utils.format_dt(t, 'f')} ({discord.utils.format_dt(t, 'R')})" if t else None


def clean(value):
    return discord.utils.escape_markdown(str(value))


def item_details(offer):
    """Collects brainrot, rarity, mutation, traits and income, where Eldorado sends them."""
    found = {}
    entries = []
    for key in ("tradeEnvironmentValues", "offerAttributeIdValues", "attributes", "offerAttributes"):
        entries += [e for e in offer.get(key) or [] if isinstance(e, dict)]
    for entry in entries:
        name = f"{entry.get('name', '')} {entry.get('id', '')}".lower()
        raw = entry.get("values", entry.get("value"))
        values = []
        for v in raw if isinstance(raw, list) else [raw]:
            if isinstance(v, dict):
                v = v.get("name") or v.get("value") or v.get("id")
            if isinstance(v, str) and entry.get("id"):
                v = v.removeprefix(f"{entry['id']}-")
            if v not in (None, ""):
                values.append(v)
        if not values:
            continue
        if "mutation" in name:
            found["Mutation"] = ", ".join(map(str, values))
        elif "trait" in name:
            found["Traits"] = ", ".join(map(str, values))
        elif "rarity" in name:
            found["rarity"] = str(values[0])
        elif "brainrot" in name and str(entry.get("name", "")).lower() == "brainrot":
            found["brainrot"] = str(values[0])
        elif isinstance(values[0], (int, float)) and ("numeric" in name or "income" in name):
            number = values[0]
            for size, unit in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
                if number >= size:
                    found["Income"] = f"${number / size:g}{unit}/s"
                    break
    return found


def image_url(offer):
    image = offer.get("mainOfferImage") or {}
    path = image.get("smallImage") or image.get("largeImage") if isinstance(image, dict) else None
    if not path:
        return None
    return path if path.startswith("http") else IMAGE_BASE + path.split("/")[-1]


def money(value):
    if not isinstance(value, dict) or value.get("amount") is None:
        return None
    symbol = "$" if value.get("currency") == "USD" else f"{value.get('currency', '')} "
    return f"{symbol}{float(value['amount']):,.2f}"


def card(color, *blocks, thumbnail=None):
    """A Components V2 message. Blocks are separated by divider lines."""
    view = discord.ui.LayoutView()
    box = discord.ui.Container(accent_colour=color)
    for i, block in enumerate(b for b in blocks if b):
        if i:
            box.add_item(discord.ui.Separator())
        text = discord.ui.TextDisplay(block[:1500])
        if i == 0 and thumbnail:
            box.add_item(discord.ui.Section(text, accessory=discord.ui.Thumbnail(thumbnail)))
        else:
            box.add_item(text)
    view.add_item(box)
    return view


def lines(*pairs):
    return "\n".join(f"**{label}:** {value}" for label, value in pairs if value)


def order_card(order, state, old_state=None, preview=False):
    label, color = LABELS.get(state, (state, 0x7289DA))
    offer = order.get("orderOfferDetails") or {}
    item = item_details(offer)
    if item:  # only for brainrot orders with details
        item.setdefault("Mutation", "None")
    if preview:
        heading = "🧪 Preview, not a new sale"
    elif old_state is None:
        heading = "🔔 New sale"
    else:
        heading = "🔄 Order update"
    title = item.get("brainrot") or offer.get("offerTitle") or "Order"
    header = f"-# {heading}\n## {clean(title)}"
    if item.get("rarity"):
        header += f"\n-# {clean(item['rarity'])}"

    total, fee = order.get("totalPrice"), (order.get("sellerPayments") or {}).get("sellerFees")
    earned = None
    if money(total) and money(fee) and total.get("currency") == fee.get("currency"):
        net = float(total["amount"]) - float(fee["amount"])
        earned = money({"amount": net, "currency": total["currency"]}) + " after fees"
    quantity = order.get("purchaseQuantity")
    buyer = order.get("buyerUsername")

    changed = (order.get("state") or {}).get("createdDate") if isinstance(order.get("state"), dict) else None
    status = label + (f" (was {old_state})" if old_state else "")
    import listing
    account = listing.account_for(order.get("offerId") or offer.get("offerId") or offer.get("id"))
    if account:
        status = f"{status}\n**Account:** {clean(account)}"
    return card(
        color,
        header,
        lines(*((k, clean(item[k])) for k in ("Mutation", "Traits", "Income") if k in item)),
        lines(("Price", money(total)), ("You get", earned),
              ("Quantity", quantity if quantity and quantity > 1 else None),
              ("Buyer", clean(buyer) if buyer else None)),
        lines(("Status", status), ("Updated", stamp(changed)),
              ("Sold", stamp(order.get("createdDate")))),
        f"-# Order {order['id']}",
        thumbnail=image_url(offer),
    )


def notice(color, text):
    now = discord.utils.format_dt(discord.utils.utcnow(), "R")
    return card(color, f"{text}\n-# {now}")


def redact(data):
    if isinstance(data, dict):
        return {k: "[hidden]" if re.search("password|secret|token|email|credential|cookie", k, re.I)
                else redact(v) for k, v in data.items()}
    if isinstance(data, list):
        return [redact(v) for v in data]
    return data


async def send_preview(api, owner):
    """Sends the newest order as a card, plus the raw data Eldorado returned for it."""
    orders = await api.recent_orders()
    if not orders:
        await owner.send(view=notice(0x95A5A6, "🧪 No orders to preview yet."))
        return
    order = await api.get(ORDER_PATH.format(orders[0]["id"]))
    await owner.send(view=order_card(order, state_of(order), preview=True))
    raw = json.dumps(redact(order), indent=2).encode()
    view = discord.ui.LayoutView()
    view.add_item(discord.ui.TextDisplay("Raw order data:"))
    view.add_item(discord.ui.File("attachment://order.json"))
    await owner.send(view=view, file=discord.File(io.BytesIO(raw), "order.json"))


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return None  # first run


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(STATE_FILE)


async def check(api, owner, known):
    """One polling pass. Returns the updated {order_id: state} map."""
    orders = {o["id"]: o for o in await api.recent_orders()}

    if known is None:
        known = {oid: state_of(o) for oid, o in orders.items()}
        await owner.send(view=notice(0x3498DB, f"### 👀 Watching your Eldorado orders\n{len(known)} existing orders loaded"))
        save_state(known)
        return known

    # Re-check unfinished orders that have dropped off the newest 50.
    for oid, old in list(known.items()):
        if oid not in orders and old not in FINAL_STATES:
            try:
                orders[oid] = await api.get(ORDER_PATH.format(oid))
            except RuntimeError as e:
                log.warning("Could not re-check order %s: %s", oid, e)

    # Oldest first, so DMs arrive in order.
    for oid, order in reversed(list(orders.items())):
        new, old = state_of(order), known.get(oid)
        if new == old:
            continue
        try:  # the single-order reply has the full item details
            order = await api.get(ORDER_PATH.format(oid))
            new = state_of(order)
        except RuntimeError as e:
            log.warning("No details for order %s: %s", oid, e)
        await owner.send(view=order_card(order, new, old))
        known[oid] = new
        save_state(known)  # saved only after the DM went through
    return known


class Bot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.watcher = None
        self.tree = discord.app_commands.CommandTree(self)

    async def setup_hook(self):
        import listing
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
        self.api = Eldorado(self.session)
        listing.setup(self)
        await self.tree.sync()
        self.watcher = asyncio.create_task(self.watch())

    async def watch(self):
        await self.wait_until_ready()
        owner = await self.fetch_user(OWNER_ID)
        known, failures = load_state(), 0
        api = self.api
        if PREVIEW:
            try:
                await send_preview(api, owner)
            except Exception:
                log.exception("Preview failed")
        while not self.is_closed():
            try:
                known = await check(api, owner, known)
                if failures >= 5:
                    await owner.send(view=notice(0x2ECC71, "✅ Eldorado connection is working again"))
                failures = 0
            except discord.Forbidden:
                log.error("Can't DM you. Share a server with the bot and allow DMs.")
            except Exception as e:
                failures += 1
                log.exception("Check failed")
                if failures == 5:
                    try:
                        await owner.send(view=notice(0xE74C3C, f"### ⚠️ I can't check your orders\n`{str(e)[:300]}`"))
                    except discord.HTTPException:
                        log.exception("Could not send the warning DM")
            # Back off while failing, up to 5 minutes.
            await asyncio.sleep(min(POLL_SECONDS * (failures + 1), 300))


if __name__ == "__main__":
    import sys
    sys.modules["bot"] = sys.modules[__name__]  # lets listing.py share this module
    Bot().run(DISCORD_TOKEN, root_logger=True)
