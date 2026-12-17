import json
import re
import os
import asyncio
import logging
import random
from typing import Optional, Dict, List, Any
from contextlib import asynccontextmanager

from fastapi import FastAPI, Query, HTTPException
from fastapi.responses import JSONResponse
from telethon import TelegramClient, sessions
from telethon import functions, types
from telethon.errors import (
    SessionPasswordNeededError,
    FloodWaitError,
    AuthKeyUnregisteredError,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("reaction-api")

ACCOUNT_FILE = "account.json"

# 🔥 Multiple Positive Reactions
POSITIVE_REACTIONS = [
    "❤️",
    "👍",
    "🔥",
    "🥰",
    "👏",
    "😁",
    "🎉",
    "⚡",
    "😍",
    "💯",
]

MAX_RETRIES = 3


def load_accounts() -> List[Dict[str, Any]]:
    if not os.path.exists(ACCOUNT_FILE):
        logger.error(f"Account file '{ACCOUNT_FILE}' not found!")
        return []

    with open(ACCOUNT_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)

    accounts = data.get("accounts", [])
    logger.info(f"Loaded {len(accounts)} account(s)")
    return accounts


def parse_telegram_link(link: str) -> Optional[Dict[str, Any]]:
    pattern_public = r"https?://t\.me/([a-zA-Z0-9_]+)/(\d+)"
    match = re.match(pattern_public, link.strip())

    if match:
        return {
            "username": match.group(1),
            "message_id": int(match.group(2)),
        }

    pattern_private = r"https?://t\.me/c/(\d+)/(\d+)"
    match = re.match(pattern_private, link.strip())

    if match:
        # Telethon expects -100 prefix for private channel/supergroup IDs
        return {
            "chat_id": int(f"-100{match.group(1)}"),
            "message_id": int(match.group(2)),
        }

    return None


async def send_view(
    client: TelegramClient,
    peer: Any,
    message_id: int,
) -> Dict[str, Any]:
    try:
        res = await client(functions.messages.GetMessagesViewsRequest(
            peer=peer,
            id=[message_id],
            increment=True,
        ))
        views_count = res.views[0].views if getattr(res, "views", None) else None
        return {"success": True, "views": views_count}

    except FloodWaitError as e:
        logger.warning(f"View flood wait {e.seconds}s")

        if e.seconds <= 30:
            await asyncio.sleep(e.seconds)
            try:
                res = await client(functions.messages.GetMessagesViewsRequest(
                    peer=peer,
                    id=[message_id],
                    increment=True,
                ))
                views_count = res.views[0].views if getattr(res, "views", None) else None
                return {"success": True, "views": views_count}
            except Exception as retry_err:
                logger.error(f"View retry failed: {type(retry_err).__name__}: {retry_err}")
                return {"success": False, "views": None}

        return {"success": False, "views": None}

    except Exception as e:
        logger.error(f"View failed: {type(e).__name__}: {e}")
        return {"success": False, "views": None}


async def send_reaction(
    client: TelegramClient,
    peer: Any,
    message_id: int,
    emoji: str,
) -> bool:
    try:
        await client(functions.messages.SendReactionRequest(
            peer=peer,
            msg_id=message_id,
            reaction=[types.ReactionEmoji(emoticon=emoji)],
            big=True,
            add_to_recent=True,
        ))
        return True

    except FloodWaitError as e:
        logger.warning(f"Flood wait {e.seconds}s")

        if e.seconds <= 30:
            await asyncio.sleep(e.seconds)
            try:
                await client(functions.messages.SendReactionRequest(
                    peer=peer,
                    msg_id=message_id,
                    reaction=[types.ReactionEmoji(emoticon=emoji)],
                    big=True,
                    add_to_recent=True,
                ))
                return True
            except Exception:
                return False

        return False

    except Exception as e:
        logger.error(f"Reaction failed: {type(e).__name__}: {e}")
        return False


async def process_message(
    link: str,
    emoji: Optional[str] = None,
    max_accounts: Optional[int] = None,
    add_views: bool = True,
    add_reactions: bool = True,
) -> Dict[str, Any]:
    parsed = parse_telegram_link(link)

    if not parsed:
        return {
            "status": "error",
            "detail": "Invalid Telegram message link",
        }

    peer = parsed.get("username", parsed.get("chat_id"))
    message_id = parsed["message_id"]

    accounts = load_accounts()

    if not accounts:
        return {
            "status": "error",
            "detail": "No accounts in account.json",
        }

    if max_accounts is not None:
        accounts = accounts[:max_accounts]

    results = []
    reaction_success = 0
    reaction_failed = 0
    view_success = 0
    view_failed = 0
    latest_views = None

    for idx, acc in enumerate(accounts):
        session_str = acc.get("session", "")
        api_id = acc.get("api_id")
        api_hash = acc.get("api_hash")

        if not all([session_str, api_id, api_hash]):
            results.append({
                "account_index": idx,
                "status": "skipped",
                "reason": "Missing fields",
            })
            continue

        selected_emoji = emoji if emoji else random.choice(POSITIVE_REACTIONS)
        string_session = sessions.StringSession(session_str)
        client = TelegramClient(string_session, api_id, api_hash)

        try:
            await client.start()

            entry: Dict[str, Any] = {"account_index": idx}

            # 1) Increment View
            if add_views:
                view_res = {"success": False, "views": None}

                for attempt in range(MAX_RETRIES):
                    view_res = await send_view(client, peer, message_id)
                    if view_res["success"]:
                        break
                    if attempt < MAX_RETRIES - 1:
                        await asyncio.sleep((attempt + 1) * 2)

                if view_res["success"]:
                    view_success += 1
                    latest_views = view_res["views"]
                    entry["view_status"] = "success"
                    entry["views_seen"] = view_res["views"]
                else:
                    view_failed += 1
                    entry["view_status"] = "failed"

            # 2) Send Reaction
            if add_reactions:
                logger.info(f"Account {idx}: connected with reaction {selected_emoji}")
                success = False

                for attempt in range(MAX_RETRIES):
                    success = await send_reaction(client, peer, message_id, selected_emoji)
                    if success:
                        break
                    if attempt < MAX_RETRIES - 1:
                        await asyncio.sleep((attempt + 1) * 2)

                if success:
                    reaction_success += 1
                    entry["reaction_status"] = "success"
                    entry["reaction"] = selected_emoji
                else:
                    reaction_failed += 1
                    entry["reaction_status"] = "failed"
                    entry["reaction"] = selected_emoji

            entry["status"] = "success" if (
                (not add_views or entry.get("view_status") == "success")
                and (not add_reactions or entry.get("reaction_status") == "success")
            ) else "partial_or_failed"

            results.append(entry)

        except SessionPasswordNeededError:
            if add_views:
                view_failed += 1
            if add_reactions:
                reaction_failed += 1
            results.append({
                "account_index": idx,
                "status": "failed",
                "reason": "2FA required",
            })

        except AuthKeyUnregisteredError:
            if add_views:
                view_failed += 1
            if add_reactions:
                reaction_failed += 1
            results.append({
                "account_index": idx,
                "status": "failed",
                "reason": "Session expired",
            })

        except Exception as e:
            if add_views:
                view_failed += 1
            if add_reactions:
                reaction_failed += 1
            results.append({
                "account_index": idx,
                "status": "failed",
                "reason": str(e),
            })

        finally:
            await client.disconnect()

    response: Dict[str, Any] = {
        "status": "completed",
        "link": link,
        "peer": str(peer),
        "message_id": message_id,
        "total_accounts": len(accounts),
        "results": results,
    }

    if add_views:
        response["views"] = {
            "success": view_success,
            "failed": view_failed,
            "latest_count": latest_views,
        }

    if add_reactions:
        response["reactions"] = {
            "success": reaction_success,
            "failed": reaction_failed,
        }

    return response


# ─── FastAPI App ──────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    if not os.path.exists(ACCOUNT_FILE):
        logger.warning(f"'{ACCOUNT_FILE}' not found")
    else:
        logger.info(f"API ready with {len(load_accounts())} accounts")
    yield


app = FastAPI(
    title="Telegram Reaction & Views API",
    version="1.1.0",
    lifespan=lifespan,
)


@app.get("/")
async def root():
    return {
        "message": "Telegram Reaction & Views API running",
        "accounts": len(load_accounts()),
        "available_reactions": POSITIVE_REACTIONS,
        "endpoints": ["/get", "/views", "/accounts"],
    }


@app.get("/get")
async def get_reaction(
    link: str = Query(...),
    emoji: Optional[str] = Query(None),
    max_accounts: Optional[int] = Query(None),
    add_views: bool = Query(True),
):
    if not link or not link.startswith(("https://t.me/", "http://t.me/")):
        raise HTTPException(status_code=400, detail="Invalid Telegram link")

    try:
        result = await process_message(
            link=link,
            emoji=emoji,
            max_accounts=max_accounts,
            add_views=add_views,
            add_reactions=True,
        )
    except Exception as e:
        logger.exception("Unexpected error")
        raise HTTPException(status_code=500, detail=str(e))

    return JSONResponse(content=result)


@app.get("/views")
async def get_views(
    link: str = Query(...),
    max_accounts: Optional[int] = Query(None),
):
    if not link or not link.startswith(("https://t.me/", "http://t.me/")):
        raise HTTPException(status_code=400, detail="Invalid Telegram link")

    try:
        result = await process_message(
            link=link,
            max_accounts=max_accounts,
            add_views=True,
            add_reactions=False,
        )
    except Exception as e:
        logger.exception("Unexpected error")
        raise HTTPException(status_code=500, detail=str(e))

    return JSONResponse(content=result)


@app.get("/accounts")
async def list_accounts():
    accounts = load_accounts()
    return {"total": len(accounts)}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=8000)
