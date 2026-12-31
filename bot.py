jackson12345242
eldo
Repository navigation
Code
Issues
Pull requests
Agents
Actions
Projects
Wiki
Security and quality
Insights
Settings
eldo
/
bot.py
in
main

Edit

Preview
Indent mode

Spaces
Indent size

4
Line wrap mode

No wrap
Editing bot.py file contents
1
2
3
4
5
6
7
8
9
10
11
12
13
14
15
16
17
18
19
20
21
22
23
24
25
26
27
28
29
30
31
32
33
34
35
36
37
38
39
40
41
42
43
44
45
46
47
48
49
50
51
52
53
54
55
56
57
58
59
60
61
62
63
64
65
66
67
68
69
70
71
72
73
74
75
76
77
78
79
80
81
82
83
84
85
86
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

Use Control + Shift + m to toggle the tab key moving focus. Alternatively, use esc then tab to move to the next interactive element on the page.
