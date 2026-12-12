# -*- coding: utf-8 -*-
"""坏令牌跨步门闩。

分片会话的会话令牌处于损坏/失效状态、且没有任何合法分片字节流落盘时，
ETag 链核验（组合完整性摘要主行）与合并完成（合并附页、摘要编号预占）
都必须跨步拒写。本模块是摘要核验层的统一防线，三个页面共用同一判定，
避免跨页面出现两套现行状态。

并发：同一会话的跨步写入按 session_no 互斥，防止两路核验连接双写摘要主行。
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Any, Iterator

from db import connect

# 令牌损坏/失效状态（shard_session.token_state 取值）
TOKEN_BAD = "令牌损坏"
TOKEN_DEAD = "令牌失效"
BAD_TOKEN_STATES = (TOKEN_BAD, TOKEN_DEAD)
# 令牌正常
TOKEN_OK = "令牌正常"

# 坏令牌拒写的统一原因前缀，三个页面必须原样呈现
REASON_PREFIX = "坏令牌拒写"

# 会话级互斥锁：同一 session_no 的跨步写入串行化
_locks: dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()


def _lock_for(session_no: str) -> threading.RLock:
    key = str(session_no or "")
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _locks[key] = lock
        return lock


@contextmanager
def session_write_lock(session_no: str) -> Iterator[None]:
    """同一会话的跨步写入互斥段，防止摘要主行双写。"""
    lock = _lock_for(session_no)
    lock.acquire()
    try:
        yield
    finally:
        lock.release()


def get_session(session_no: str) -> dict[str, Any] | None:
    sno = str(session_no or "").strip()
    if not sno:
        return None
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM shard_session WHERE session_no=?",
            (sno,),
        ).fetchone()
    return dict(row) if row else None


def get_chain(chain_no: str) -> dict[str, Any] | None:
    cno = str(chain_no or "").strip()
    if not cno:
        return None
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM etag_chain WHERE chain_no=?",
            (cno,),
        ).fetchone()
    return dict(row) if row else None


def is_bad_token(session: dict[str, Any] | None) -> bool:
    if not session:
        return False
    return str(session.get("token_state") or TOKEN_OK) in BAD_TOKEN_STATES


def landed_parts(session_no: str) -> list[dict[str, Any]]:
    """该会话已经合法落盘的分片实体（不含缺口/损坏状态的影子片）。"""
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM shard_part WHERE session_no=? ORDER BY id",
            (str(session_no or ""),),
        ).fetchall()
    parts = [dict(r) for r in rows]
    good: list[dict[str, Any]] = []
    for part in parts:
        # 处于异常状态的分片不算合法字节流落盘
        if str(part.get("status") or "") in {"缺口", "摘要不符", "尺寸越界"}:
            continue
        try:
            if int(float(part.get("byte_len") or 0)) <= 0:
                continue
        except (TypeError, ValueError):
            continue
        good.append(part)
    return good


def reject_reason(session: dict[str, Any] | None) -> str:
    """三页统一的坏令牌拒写原因。"""
    state = str((session or {}).get("token_state") or TOKEN_BAD)
    sno = str((session or {}).get("session_no") or "未知会话")
    return f"{REASON_PREFIX}：会话 {sno} 会话令牌{state.replace('令牌', '')}，且无合法分片字节流落盘，禁止跨步写入组合完整性摘要"


def ensure_summary_writable(session_no: str) -> dict[str, Any]:
    """摘要核验层跨步防线。

    供 ETag 链核验队列与合并完成附页在落库前调用。
    令牌损坏/失效即驳回（无论是否已有分片，损坏令牌一律不得跨步写摘要），
    返回会话字典；不满足时抛 ValueError，由 HTTP 层转 400。
    """
    session = get_session(session_no)
    if session is None:
        raise ValueError(f"{REASON_PREFIX}：会话 {session_no} 不存在，无法核验会话令牌")
    if is_bad_token(session):
        raise ValueError(reject_reason(session))
    if not landed_parts(session_no):
        raise ValueError(
            f"{REASON_PREFIX}：会话 {session_no} 尚无合法分片字节流落盘，"
            "空壳会话不得跨步写入组合完整性摘要"
        )
    return session


def ensure_chain_mergeable(chain_no: str) -> dict[str, Any]:
    """合并附页防线：链必须存在、其会话令牌必须健康且链本身可合并。

    防止合并完成附页把坏令牌下跨步生成的影子摘要误标为齐套可合并，
    也防止在拒写期间预占摘要链编号。
    """
    chain = get_chain(chain_no)
    if chain is None:
        raise ValueError(f"{REASON_PREFIX}：链号 {chain_no} 不存在，合并附页不得预占摘要链编号")
    session = ensure_summary_writable(str(chain.get("session_no") or ""))
    if str(chain.get("status") or "") in {"摘要不符", "缺口", "尺寸越界", "已中止", "已过期"}:
        raise ValueError(
            f"{REASON_PREFIX}：链 {chain_no} 状态为 {chain.get('status')}，"
            "不是齐套可合并摘要，合并附页拒绝写入"
        )
    return {"session": session, "chain": chain}


# ---------------------------------------------------------------------------
# 账实核对：影子摘要侦测（失败测乙的对账防线）
# ---------------------------------------------------------------------------

def shadow_chains() -> list[dict[str, Any]]:
    """坏令牌会话名下不应存在的组合摘要主行（影子摘要）。"""
    out: list[dict[str, Any]] = []
    with connect() as conn:
        sessions = [dict(r) for r in conn.execute("SELECT * FROM shard_session").fetchall()]
        for sess in sessions:
            if not is_bad_token(sess):
                continue
            rows = conn.execute(
                "SELECT * FROM etag_chain WHERE session_no=?",
                (sess["session_no"],),
            ).fetchall()
            for row in rows:
                item = dict(row)
                item["shadow_reason"] = reject_reason(sess)
                out.append(item)
    return out


def shadow_merges() -> list[dict[str, Any]]:
    """挂在影子摘要链上的合并附页记录（含被预占的摘要链编号）。"""
    out: list[dict[str, Any]] = []
    shadow_chain_nos = {str(item.get("chain_no")) for item in shadow_chains()}
    if not shadow_chain_nos:
        return out
    with connect() as conn:
        for cno in shadow_chain_nos:
            rows = conn.execute("SELECT * FROM merge_complete WHERE chain_no=?", (cno,)).fetchall()
            for row in rows:
                item = dict(row)
                item["shadow_reason"] = "坏令牌影子摘要链被合并附页预占编号"
                out.append(item)
    return out


def reconcile() -> dict[str, Any]:
    """跨表账实核对：摘要主行、会话关联边、合并附页必须齐整。"""
    chains = shadow_chains()
    merges = shadow_merges()
    return {
        "balanced": not chains and not merges,
        "shadow_chain_count": len(chains),
        "shadow_merge_count": len(merges),
        "shadow_chains": chains,
        "shadow_merges": merges,
    }


def guard_snapshot(ref: str = "") -> dict[str, Any]:
    """三页共用的门闩现行状态快照（保证跨页面只有一套现行状态）。"""
    with connect() as conn:
        sessions = [dict(r) for r in conn.execute("SELECT * FROM shard_session ORDER BY id").fetchall()]
    entries: list[dict[str, Any]] = []
    blocked = 0
    for sess in sessions:
        sno = str(sess.get("session_no") or "")
        bad = is_bad_token(sess)
        parts = landed_parts(sno)
        with connect() as conn:
            chain_rows = conn.execute(
                "SELECT chain_no, status FROM etag_chain WHERE session_no=?",
                (sno,),
            ).fetchall()
            chain_nos = [r["chain_no"] for r in chain_rows]
            merge_count = 0
            for cno in chain_nos:
                merge_count += conn.execute(
                    "SELECT COUNT(*) AS c FROM merge_complete WHERE chain_no=?",
                    (cno,),
                ).fetchone()["c"]
        if bad:
            blocked += 1
            reason = reject_reason(sess)
            writable = False
        elif not parts:
            reason = f"会话 {sno} 尚无合法分片字节流落盘，摘要暂不可写"
            writable = False
        else:
            reason = f"会话 {sno} 令牌正常且分片已合法落盘，组合摘要可写"
            writable = True
        entries.append(
            {
                "session_no": sno,
                "token_state": str(sess.get("token_state") or TOKEN_OK),
                "writable": writable,
                "blocked": bad,
                "reason": reason,
                "landed_parts": len(parts),
                "chain_count": len(chain_nos),
                "merge_count": merge_count,
            }
        )
    if ref:
        entries = [e for e in entries if ref in e["session_no"]] or entries
    return {
        "ref": ref,
        "blocked_sessions": blocked,
        "entries": entries,
        "reconcile": reconcile(),
        "rule": "坏令牌标记与可写摘要标记严禁并写；令牌未修复前 ETag 链与合并附页同步拒写",
    }
