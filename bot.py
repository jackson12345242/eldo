"""DMs you on Discord when an Eldorado order arrives or changes state."""
import asyncio
import json
import logging
import os
import time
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

BASE = "https://www.eldorado.gg"
TOKEN_PATH = "/api/authentication/seller/token"
ORDERS_PATH = "/api/v1/orders/me/seller/orders"
ORDER_PATH = "/api/v1/orders/me/{}"

FINAL_STATES = {"Completed", "Canceled"}
LABELS = {
    "Paid": ("🛒 Paid, automatic delivery in progress", 0xF1C40F),
    "Delivered": ("📦 Delivered, waiting for buyer to confirm", 0x3498DB),
    "Received": ("✅ Buyer confirmed receipt", 0x2ECC71),
    "Completed": ("💰 Order completed", 0x27AE60),
    "Disputed": ("⚠️ Order disputed", 0xE74C3C),
    "Canceled": ("❌ Order canceled", 0x95A5A6),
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


def build_embed(order, state, old_state=None):
    title, color = LABELS.get(state, (f"Order status: {state}", 0x7289DA))
    if old_state is None:
        title = f"🔔 New order: {state}"
    offer = order.get("orderOfferDetails") or {}
    price = order.get("totalPrice") or {}
    embed = discord.Embed(title=title, color=color)
    embed.description = str(offer.get("offerTitle") or "Order")[:4000]
    embed.add_field(name="Buyer", value=order.get("buyerUsername") or "Unknown")
    if price.get("amount") is not None:
        embed.add_field(name="Total", value=f"{price['amount']} {price.get('currency', '')}")
    if order.get("purchaseQuantity"):
        embed.add_field(name="Quantity", value=str(order["purchaseQuantity"]))
    if old_state:
        embed.add_field(name="Change", value=f"{old_state} → {state}", inline=False)
    embed.set_footer(text=f"Order ID: {order['id']}")
    return embed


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
        await owner.send(f"👀 Now watching your Eldorado orders ({len(known)} existing orders loaded).")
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
        await owner.send(embed=build_embed(order, new, old))
        known[oid] = new
        save_state(known)  # saved only after the DM went through
    return known


class Bot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.watcher = None

    async def setup_hook(self):
        self.watcher = asyncio.create_task(self.watch())

    async def watch(self):
        await self.wait_until_ready()
        owner = await self.fetch_user(OWNER_ID)
        known, failures = load_state(), 0
        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            api = Eldorado(session)
            while not self.is_closed():
                try:
                    known = await check(api, owner, known)
                    if failures >= 5:
                        await owner.send("✅ Eldorado connection is working again.")
                    failures = 0
                except discord.Forbidden:
                    log.error("Can't DM you. Share a server with the bot and allow DMs.")
                except Exception as e:
                    failures += 1
                    log.exception("Check failed")
                    if failures == 5:
                        try:
                            await owner.send(f"⚠️ I can't check your orders: `{str(e)[:300]}`")
                        except discord.HTTPException:
                            log.exception("Could not send the warning DM")
                # Back off while failing, up to 5 minutes.
                await asyncio.sleep(min(POLL_SECONDS * (failures + 1), 300))


if __name__ == "__main__":
    Bot().run(DISCORD_TOKEN, root_logger=True)
