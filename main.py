
import os
import secrets
import hashlib
import sqlite3
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands
from aiohttp import web, ClientSession

DISCORD_TOKEN = os.environ["DISCORD_TOKEN"]
GROQ_API_KEY = os.environ["GROQ_API_KEY"]
OWNER_ID = int(os.environ["OWNER_ID"])
PORT = int(os.environ.get("PORT", "8080"))
DB_PATH = os.environ.get("DB_PATH", "gateway.db")
DAILY_LIMIT = 10

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tokens (
            token_hash TEXT PRIMARY KEY,
            active INTEGER DEFAULT 1
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS usage (
            token_hash TEXT,
            day TEXT,
            count INTEGER DEFAULT 0,
            PRIMARY KEY(token_hash, day)
        )
    """)
    return conn

def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()

def today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")

def reserve_request(token_hash):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT count FROM usage WHERE token_hash=? AND day=?",
            (token_hash, today())
        ).fetchone()
        used = row[0] if row else 0

        if used >= DAILY_LIMIT:
            conn.rollback()
            return False

        conn.execute("""
            INSERT INTO usage(token_hash, day, count) VALUES(?,?,1)
            ON CONFLICT(token_hash, day) DO UPDATE SET count=count+1
        """, (token_hash, today()))
        conn.commit()
        return True
    finally:
        conn.close()

async def proxy_handler(request):
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return web.json_response({"error": "Missing bearer token"}, status=401)

    token_hash = hash_token(auth[7:].strip())

    conn = db()
    try:
        row = conn.execute(
            "SELECT active FROM tokens WHERE token_hash=?",
            (token_hash,)
        ).fetchone()
    finally:
        conn.close()

    if not row or not row[0]:
        return web.json_response({"error": "Invalid token"}, status=401)

    if not reserve_request(token_hash):
        return web.json_response({"error": "Daily limit reached"}, status=429)

    try:
        payload = await request.json()
        async with request.app["session"].post(
            "https://api.groq.com/openai/v1/chat/completions",
            json=payload,
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"}
        ) as response:
            body = await response.text()
            return web.Response(
                text=body,
                status=response.status,
                content_type="application/json"
            )
    except Exception:
        return web.json_response({"error": "Gateway request failed"}, status=502)

async def health(request):
    return web.json_response({"status": "ok"})

class Bot(commands.Bot):
    async def setup_hook(self):
        await self.tree.sync()

        app = web.Application()
        app["session"] = ClientSession()
        app.router.add_post("/v1/chat/completions", proxy_handler)
        app.router.add_get("/", health)
        app.router.add_get("/health", health)

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", PORT)
        await site.start()
        self.web_runner = runner
        print(f"Gateway running on port {PORT}")

intents = discord.Intents.default()
bot = Bot(command_prefix="!", intents=intents)

@bot.tree.command(name="generate", description="Generate gateway tokens")
@app_commands.describe(which="Provider", amount="Number of tokens (1-100)")
@app_commands.choices(which=[
    app_commands.Choice(name="groq", value="groq")
])
async def generate(
    interaction: discord.Interaction,
    which: app_commands.Choice[str],
    amount: app_commands.Range[int, 1, 100]
):
    if interaction.user.id != OWNER_ID:
        await interaction.response.send_message("Owner only.", ephemeral=True)
        return

    tokens = []
    conn = db()
    try:
        for _ in range(amount):
            token = "gw_" + secrets.token_urlsafe(32)
            conn.execute(
                "INSERT INTO tokens(token_hash) VALUES(?)",
                (hash_token(token),)
            )
            tokens.append(token)
        conn.commit()
    finally:
        conn.close()

        messages = []
    current = "Your gateway tokens (keep them private):\n"

    for token in tokens:
        line = f"`{token}`\n"
        if len(current) + len(line) > 1800:
            messages.append(current)
            current = ""
        current += line

    if current:
        messages.append(current)

    await interaction.response.send_message(
        messages[0],
        ephemeral=True
    )

    for message in messages[1:]:
        await interaction.followup.send(
            message,
            ephemeral=True
        )
    )

@bot.tree.command(name="revoke_all", description="Revoke all gateway tokens")
async def revoke_all(interaction: discord.Interaction):
    if interaction.user.id != OWNER_ID:
        await interaction.response.send_message("Owner only.", ephemeral=True)
        return

    conn = db()
    conn.execute("UPDATE tokens SET active=0")
    conn.commit()
    conn.close()

    await interaction.response.send_message(
        "All gateway tokens revoked.", ephemeral=True
    )

bot.run(DISCORD_TOKEN)
