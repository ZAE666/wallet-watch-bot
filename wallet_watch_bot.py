#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Wallet Watch Bot —— 钱包监控 Telegram 机器人

配置：改下面「配置区」，或用环境变量覆盖。
"""

import asyncio
import contextlib
import json
import logging
import os
import re
from datetime import datetime, timezone
from decimal import Decimal
from functools import wraps
from pathlib import Path

import httpx
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes

# 兼容不同版本的 PTB：新版用 link_preview_options
try:
    from telegram import LinkPreviewOptions
    NO_PREVIEW = {"link_preview_options": LinkPreviewOptions(is_disabled=True)}
except ImportError:  # 老版本
    NO_PREVIEW = {"disable_web_page_preview": True}

# ───────────────────────── 配置区 ─────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN", "")        # @BotFather 给的 token
OWNER_ID = int(os.getenv("OWNER_ID", "0"))    # 你自己的 Telegram 数字 ID

# 免费公共 RPC，不需要 API Key。换链只改这两行。
RPC_URL = os.getenv("RPC_URL", "https://ethereum-rpc.publicnode.com")
CHAIN_NAME = os.getenv("CHAIN_NAME", "Ethereum")
SYMBOL = os.getenv("SYMBOL", "ETH")
EXPLORER = os.getenv("EXPLORER", "https://etherscan.io")

POLL_SECONDS = int(os.getenv("POLL_SECONDS", "30"))  # 轮询间隔（秒）
MAX_BLOCK_SCAN = int(os.getenv("MAX_BLOCK_SCAN", "3"))   # 回扫几个区块找交易
FETCH_TX_DETAILS = os.getenv("FETCH_TX_DETAILS", "1") not in ("0", "false", "False")

DATA_FILE = Path(__file__).with_name("watchlist.json")
# ──────────────────────────────────────────────────────────

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("watchbot")
# httpx 默认把每个请求都打成 INFO，手机长期跑会把日志撑爆
logging.getLogger("httpx").setLevel(logging.WARNING)

ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
OPERATOR = os.getenv("OPERATOR", "")

# 全局：监听列表 + HTTP 客户端
WATCH: dict = {}
CLIENT: "httpx.AsyncClient | None" = None
MONITOR_TASK: "asyncio.Task | None" = None


# ───────────────────────── 工具函数 ─────────────────────────
def load_watchlist() -> dict:
    if DATA_FILE.exists():
        try:
            return json.loads(DATA_FILE.read_text(encoding="utf-8"))
        except Exception:
            log.warning("watchlist.json 损坏，已重置为空")
    return {}


def save():
    """原子写入，避免断电写坏文件。"""
    tmp = DATA_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(WATCH, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(DATA_FILE)


def short(addr: str) -> str:
    return f"{addr[:6]}…{addr[-4:]}"


def fmt(wei: int) -> str:
    """wei -> 人类可读金额"""
    v = Decimal(wei) / Decimal(10 ** 18)
    s = f"{v:,.6f}".rstrip("0").rstrip(".")
    return s or "0"


class RPCError(Exception):
    pass


async def rpc(method: str, params: list):
    """调一次 JSON-RPC。失败抛 RPCError。"""
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    try:
        resp = await CLIENT.post(RPC_URL, json=payload, timeout=20)
        data = resp.json()
    except Exception as e:
        raise RPCError(f"网络错误: {e}") from e
    if isinstance(data, dict) and data.get("error"):
        raise RPCError(f"{method}: {data['error']}")
    return data.get("result")


async def get_balance(addr: str) -> int:
    return int(await rpc("eth_getBalance", [addr, "latest"]), 16)


async def get_block_number() -> int:
    return int(await rpc("eth_blockNumber", []), 16)


async def find_txs(addr: str, latest_block: int) -> list:
    """
    余额变了，去最近几个区块里把相关的交易捞出来。
    只回扫 MAX_BLOCK_SCAN 个块——手机上不能扫全链，流量顶不住。
    """
    start = max(1, latest_block - MAX_BLOCK_SCAN + 1)
    hits = []
    for n in range(latest_block, start - 1, -1):
        blk = await rpc("eth_getBlockByNumber", [hex(n), True])
        if not blk or not blk.get("transactions"):
            continue
        for tx in blk["transactions"]:
            frm = (tx.get("from") or "").lower()
            to = (tx.get("to") or "").lower()
            if addr in (frm, to):
                hits.append(tx)
        if len(hits) >= 3:
            break
    return hits


# ───────────────────────── 推送 ─────────────────────────
async def notify(bot, addr: str, meta: dict, prev: int, now: int, block: int):
    delta = now - prev
    head = "🟢 转入" if delta > 0 else "🔴 转出"
    lines = [
        f"<b>{head} {fmt(abs(delta))} {SYMBOL}</b>",
        f"地址 <code>{addr}</code>"
        + (f"（{meta['label']}）" if meta.get("label") else ""),
        f"余额 {fmt(prev)} → <b>{fmt(now)}</b>",
        f"区块 {block:,}",
    ]

    if FETCH_TX_DETAILS:
        try:
            txs = await find_txs(addr, block)
        except RPCError as e:
            txs = []
            log.warning("取交易详情失败: %s", e)
        for tx in txs[:3]:
            frm = (tx.get("from") or "").lower()
            to = (tx.get("to") or "").lower()
            val = int(tx.get("value", "0x0"), 16)
            arrow = "→ 我" if to == addr else "我 →"
            lines.append(f"\n<code>{short(frm)}</code> {arrow} <code>{short(to)}</code>  {fmt(val)}")
            lines.append(f'<a href="{EXPLORER}/tx/{tx["hash"]}">查看交易</a>')
        if not txs:
            lines.append(
                f"\n（最近 {MAX_BLOCK_SCAN} 个区块内没找到对应交易，"
                f"可能是更早的区块或内部转账）"
            )
            lines.append(f'<a href="{EXPLORER}/address/{addr}">在浏览器查看</a>')
    else:
        lines.append(f'<a href="{EXPLORER}/address/{addr}">在浏览器查看</a>')

    try:
        await bot.send_message(
            OWNER_ID, "\n".join(lines),
            parse_mode=ParseMode.HTML,
            **NO_PREVIEW,
        )
    except Exception as e:
        log.warning("推送失败: %s", e)


# ───────────────────────── 监控主循环 ─────────────────────────
async def monitor(app):
    global WATCH
    while True:
        try:
            if WATCH:
                latest = await get_block_number()
                for addr, meta in list(WATCH.items()):
                    bal = await get_balance(addr)
                    prev = meta.get("balance")
                    if prev is None:
                        meta["balance"] = bal
                        meta["block"] = latest
                        save()
                        continue
                    if bal != int(prev):
                        await notify(app.bot, addr, meta, int(prev), bal, latest)
                        meta["balance"] = bal
                        meta["block"] = latest
                        save()
        except asyncio.CancelledError:
            raise
        except RPCError as e:
            log.warning("RPC 异常: %s", e)
        except Exception:
            log.exception("监控循环异常")
        await asyncio.sleep(POLL_SECONDS)


# ───────────────────────── 权限 ─────────────────────────
def owner_only(fn):
    @wraps(fn)
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if OWNER_ID and (not user or user.id != OWNER_ID):
            if update.effective_message:
                await update.effective_message.reply_text("⛔ 这是私人机器人。")
            return
        return await fn(update, ctx)
    return wrapper


# ───────────────────────── 命令 ─────────────────────────
@owner_only
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "👀 <b>钱包监控机器人</b>\n\n"
        f"链：{CHAIN_NAME}　轮询：{POLL_SECONDS}s\n\n"
        "<b>命令</b>\n"
        "/watch <code>0x地址</code> [备注]　添加\n"
        "/unwatch <code>0x地址</code>　移除\n"
        "/list　查看列表\n"
        "/status　运行状态",
        parse_mode=ParseMode.HTML,
    )


@owner_only
async def cmd_watch(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    args = ctx.args or []
    if not args:
        await msg.reply_text("用法：/watch 0x地址 [备注]")
        return
    addr = args[0].strip()
    if not ADDR_RE.match(addr):
        await msg.reply_text("❌ 地址格式不对，需要 0x + 40 位十六进制")
        return
    addr = addr.lower()
    if addr in WATCH:
        await msg.reply_text("这个地址已经在监控里了。")
        return

    await msg.reply_text("🔍 读取初始余额…")
    try:
        bal = await get_balance(addr)
        blk = await get_block_number()
    except RPCError as e:
        await msg.reply_text(f"❌ RPC 失败：{e}")
        return

    WATCH[addr] = {
        "label": " ".join(args[1:])[:32],
        "balance": bal,
        "block": blk,
        "added": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    save()
    await msg.reply_text(
        f"✅ 已开始监控\n<code>{addr}</code>\n当前余额 {fmt(bal)} {SYMBOL}",
        parse_mode=ParseMode.HTML,
    )


@owner_only
async def cmd_unwatch(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    args = ctx.args or []
    if not args:
        await msg.reply_text("用法：/unwatch 0x地址")
        return
    addr = args[0].strip().lower()
    if addr not in WATCH:
        await msg.reply_text("这个地址不在监控列表里。")
        return
    WATCH.pop(addr)
    save()
    await msg.reply_text(f"🗑 已移除 {short(addr)}")


@owner_only
async def cmd_list(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not WATCH:
        await msg.reply_text("监控列表是空的。用 /watch 添加一个地址。")
        return
    lines = [f"<b>监控中（{len(WATCH)}）</b>"]
    for addr, meta in WATCH.items():
        label = f"（{meta['label']}）" if meta.get("label") else ""
        bal = fmt(int(meta.get("balance") or 0))
        lines.append(f"\n<code>{addr}</code> {label}\n　{bal} {SYMBOL}")
    await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


@owner_only
async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    try:
        import time
        t0 = time.monotonic()
        blk = await get_block_number()
        ms = int((time.monotonic() - t0) * 1000)
        await msg.reply_text(
            f"✅ RPC 正常（{ms} ms）\n"
            f"链：{CHAIN_NAME}\n"
            f"区块：{blk:,}\n"
            f"监控地址：{len(WATCH)}\n"
            f"轮询：{POLL_SECONDS}s",
        )
    except RPCError as e:
        await msg.reply_text(f"❌ RPC 不通：{e}")


# ───────────────────────── 启动 ─────────────────────────
async def post_init(app):
    global CLIENT, WATCH, MONITOR_TASK
    WATCH = load_watchlist()
    CLIENT = httpx.AsyncClient()
    # 这里不能用 app.create_task()：post_init 时 app 还没 running，
    # 任务不会被持有/等待，可能被回收或退出时挂住。自己拿引用、退出时取消。
    MONITOR_TASK = asyncio.create_task(monitor(app))
    log.info("已启动：链=%s 地址数=%d", CHAIN_NAME, len(WATCH))


async def post_shutdown(app):
    global MONITOR_TASK
    if MONITOR_TASK:
        MONITOR_TASK.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await MONITOR_TASK
        MONITOR_TASK = None
    if CLIENT:
        await CLIENT.aclose()


def main():
    if not BOT_TOKEN:
        raise SystemExit("❌ 没有 BOT_TOKEN。请设置环境变量或直接改代码顶部。")
    if not OWNER_ID:
        raise SystemExit("❌ 没有 OWNER_ID。请设置你的 Telegram 数字 ID。")

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("watch", cmd_watch))
    app.add_handler(CommandHandler("unwatch", cmd_unwatch))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("status", cmd_status))

    log.info("连接 %s (%s)…", CHAIN_NAME, RPC_URL)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
