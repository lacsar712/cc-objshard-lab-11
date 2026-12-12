# -*- coding: utf-8 -*-
"""坏令牌跨步拦截验收。

覆盖三处假绿：
- 失败测甲：会话令牌损坏时，组合完整性摘要主行不得落库；
- 失败测乙：合并完成附页不得把坏令牌影子摘要标为齐套可合并、不得预占编号；
- 争用失败测：两路并发抢写同一会话的组合摘要，摘要主行不得双写。
另含：修复后同步开放、三页状态一致、在线切流压测零失败。
"""
import threading

import pytest

from db import connect
from seed import seed_data
from services import completes_svc, etags_svc, sessions_svc, token_guard
from services.shard_gate import triage

ACTOR = "admin"
BAD_SESSION = "SES-OLD"
OK_SESSION = "SES-OK"


@pytest.fixture()
def booted(tmp_path, monkeypatch):
    monkeypatch.setenv("OBJSHARD_DATA", str(tmp_path / "guard"))
    seed_data()
    return tmp_path


def _chain_payload(session_no, chain_no, etag="0123456789abcdef0123456789abcdef-2"):
    return {
        "chain_no": chain_no,
        "session_no": session_no,
        "part_count": 2,
        "composite_etag": etag,
        "status": "待核",
    }


def _merge_payload(chain_no, merge_no, etag="0123456789abcdef0123456789abcdef-2"):
    return {
        "merge_no": merge_no,
        "chain_no": chain_no,
        "object_etag": etag,
        "merged_bytes": 40,
        "status": "待合并",
    }


def _count(table, where="", args=()):
    with connect() as conn:
        sql = f"SELECT COUNT(*) AS c FROM {table}" + (f" WHERE {where}" if where else "")
        return conn.execute(sql, args).fetchone()["c"]


# --------------------------------------------------------------------------
# 失败测甲：坏令牌会话不得落库组合完整性摘要主行
# --------------------------------------------------------------------------

def test_甲_坏令牌拒绝写组合摘要主行(booted):
    before = _count("etag_chain")
    with pytest.raises(ValueError) as exc:
        etags_svc.create_item(_chain_payload(BAD_SESSION, "ET-SHADOW-1"), ACTOR)
    assert token_guard.REASON_PREFIX in str(exc.value)
    assert "令牌损坏" in str(exc.value)
    # 主行确实没有新增
    assert _count("etag_chain") == before
    assert _count("etag_chain", "session_no=?", (BAD_SESSION,)) == 0


def test_甲_坏令牌拒绝原因三处同源(booted):
    # 会话卡片侧
    snap = token_guard.guard_snapshot()
    entry = next(e for e in snap["entries"] if e["session_no"] == BAD_SESSION)
    assert entry["blocked"] is True and entry["writable"] is False
    assert token_guard.REASON_PREFIX in entry["reason"]
    # ETag 链核验队列侧
    with pytest.raises(ValueError) as exc_etag:
        etags_svc.create_item(_chain_payload(BAD_SESSION, "ET-SHADOW-2"), ACTOR)
    # 合并完成附页侧（先建一个不存在的链号也要被拦，且不得预占编号）
    with pytest.raises(ValueError) as exc_merge:
        completes_svc.create_item(_merge_payload("ET-GHOST", "MRG-GHOST"), ACTOR)
    for exc in (exc_etag, exc_merge):
        assert token_guard.REASON_PREFIX in str(exc.value)
    assert entry["reason"].split("：", 1)[1] in str(exc_etag.value)


def test_甲_空壳会话无分片同样拒写(booted, tmp_path, monkeypatch):
    # 令牌正常但没有任何合法分片落盘，也不得跨步写摘要
    monkeypatch.setenv("OBJSHARD_DATA", str(tmp_path / "empty"))
    seed_data()
    with connect() as conn:
        conn.execute(
            "INSERT INTO shard_session(session_no,bucket_code,object_key,part_size,declared_parts,"
            "status,token_state,token_reason,actor,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("SES-EMPTY", "BKT-HOT", "x.bin", 8.0, 1.0, "草稿", "令牌正常", "", "t",
             "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
        )
        conn.commit()
    with pytest.raises(ValueError) as exc:
        etags_svc.create_item(_chain_payload("SES-EMPTY", "ET-EMPTY"), ACTOR)
    assert "无合法分片字节流落盘" in str(exc.value)
    assert _count("etag_chain", "session_no=?", ("SES-EMPTY",)) == 0


# --------------------------------------------------------------------------
# 失败测乙：合并附页不得把坏令牌影子摘要标为齐套可合并，不得预占编号
# --------------------------------------------------------------------------

def test_乙_坏令牌链合并附页拒写且不预占(booted):
    # 即使绕过核验队列直接塞入一条影子链，合并附页也必须拒写
    with connect() as conn:
        conn.execute(
            "INSERT INTO etag_chain(chain_no,session_no,part_count,composite_etag,status,note,actor,"
            "created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("ET-SHADOW", BAD_SESSION, 2.0, "f" * 32 + "-2", "待核", "影子", "t",
             "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
        )
        conn.commit()
    before = _count("merge_complete")
    with pytest.raises(ValueError) as exc:
        completes_svc.create_item(_merge_payload("ET-SHADOW", "MRG-SHADOW"), ACTOR)
    assert token_guard.REASON_PREFIX in str(exc.value)
    assert _count("merge_complete") == before
    assert _count("merge_complete", "chain_no=?", ("ET-SHADOW",)) == 0
    # 对账必须把影子摘要识别出来，账实失衡
    rec = token_guard.reconcile()
    assert rec["balanced"] is False
    assert rec["shadow_chain_count"] == 1
    assert any(c["chain_no"] == "ET-SHADOW" for c in rec["shadow_chains"])
    # 阻断队列要上报
    texts = " ".join(i["text"] for i in triage()["items"])
    assert "影子" in texts and BAD_SESSION in texts


def test_乙_坏令牌链不得改标为可合并(booted):
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO etag_chain(chain_no,session_no,part_count,composite_etag,status,note,actor,"
            "created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("ET-SHADOW2", BAD_SESSION, 2.0, "e" * 32 + "-2", "摘要不符", "影子", "t",
             "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
        )
        chain_id = cur.lastrowid
        cur2 = conn.execute(
            "INSERT INTO merge_complete(merge_no,chain_no,object_etag,merged_bytes,status,note,actor,"
            "created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("MRG-SHADOW2", "ET-SHADOW2", "e" * 32 + "-2", 40.0, "摘要不符", "影子", "t",
             "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
        )
        merge_id = cur2.lastrowid
        conn.commit()
    with pytest.raises(ValueError):
        etags_svc.update_status(chain_id, "已核对", ACTOR)
    with pytest.raises(ValueError):
        completes_svc.update_status(merge_id, "待出站", ACTOR)


# --------------------------------------------------------------------------
# 争用失败测：两路并发抢写，摘要主行不得双写、附页计数不得偏
# --------------------------------------------------------------------------

def test_争用_坏令牌并发两路全拒且零主行(booted):
    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def worker(chain_no):
        barrier.wait()
        try:
            etags_svc.create_item(_chain_payload(BAD_SESSION, chain_no), ACTOR)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=("ET-RACE-1",))
    t2 = threading.Thread(target=worker, args=("ET-RACE-2",))
    t1.start(); t2.start(); t1.join(); t2.join()
    assert len(errors) == 2
    assert all(token_guard.REASON_PREFIX in str(e) for e in errors)
    assert _count("etag_chain", "session_no=?", (BAD_SESSION,)) == 0
    assert token_guard.reconcile()["balanced"] is True


def test_争用_健康会话并发同链号只允许一条(booted):
    # 互斥保护本身要有效：同链号并发，恰好一条成功
    outcomes: list[str] = []
    barrier = threading.Barrier(2)
    lock = threading.Lock()

    def worker():
        barrier.wait()
        try:
            etags_svc.create_item(_chain_payload(OK_SESSION, "ET-RACE-OK"), ACTOR)
            with lock:
                outcomes.append("ok")
        except Exception as exc:  # noqa: BLE001
            with lock:
                outcomes.append("fail:" + str(exc)[:12])

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start(); t2.start(); t1.join(); t2.join()
    assert outcomes.count("ok") == 1
    assert len(outcomes) == 2
    assert _count("etag_chain", "chain_no=?", ("ET-RACE-OK",)) == 1


# --------------------------------------------------------------------------
# 状态一致性：修复后两处同步开放，坏令牌标记与可写标记严禁并写
# --------------------------------------------------------------------------

def test_修复令牌后两处同步开放(booted):
    # 修复前：两处都拒
    with pytest.raises(ValueError):
        etags_svc.create_item(_chain_payload(BAD_SESSION, "ET-AFTER-1"), ACTOR)
    sess_row = sessions_svc.list_items()
    sid = next(r["id"] for r in sess_row if r["session_no"] == BAD_SESSION)
    sessions_svc.repair_token(sid, ACTOR)
    # 修复后但仍无合法分片：依旧拒写（不能只有令牌好就放行）
    with pytest.raises(ValueError) as exc:
        etags_svc.create_item(_chain_payload(BAD_SESSION, "ET-AFTER-2"), ACTOR)
    assert "无合法分片字节流落盘" in str(exc.value)
    # 补登合法分片落盘后：ETag 链与合并附页同步开放
    with connect() as conn:
        ts = "2026-01-01T00:00:00+00:00"
        conn.execute(
            "INSERT INTO shard_part(part_no,session_no,byte_len,body_md5,status,note,actor,"
            "created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("1", BAD_SESSION, 19.0, "d" * 32, "已核对", "补录", "t", ts, ts),
        )
        conn.commit()
    chain = etags_svc.create_item(_chain_payload(BAD_SESSION, "ET-AFTER-3"), ACTOR)
    assert chain["session_no"] == BAD_SESSION
    merge = completes_svc.create_item(_merge_payload("ET-AFTER-3", "MRG-AFTER-3"), ACTOR)
    assert merge["chain_no"] == "ET-AFTER-3"
    # 门闩现行状态翻转且全表平衡
    snap = token_guard.guard_snapshot()
    entry = next(e for e in snap["entries"] if e["session_no"] == BAD_SESSION)
    assert entry["writable"] is True and entry["blocked"] is False
    assert token_guard.reconcile()["balanced"] is True


def test_三页门闩状态同源且坏标与可写不并写(booted):
    bundles = [
        sessions_svc.page_bundle()["token_guard"],
        etags_svc.page_bundle()["token_guard"],
        completes_svc.page_bundle()["token_guard"],
    ]
    serial = [{e["session_no"]: (e["blocked"], e["writable"]) for e in b["entries"]} for b in bundles]
    assert serial[0] == serial[1] == serial[2]
    for mapping in serial:
        for blocked, writable in mapping.values():
            assert not (blocked and writable)


# --------------------------------------------------------------------------
# 在线切流压测：坏令牌跨步拦截连续零失败（失败=本应拒写却写进去）
# --------------------------------------------------------------------------

def test_在线切流压测坏令牌拦截零失败(booted):
    iterations = 201  # 3 的倍数：每轮含 2 个坏令牌请求 + 1 个健康会话请求
    bad_attempts = 0
    good_attempts = 0
    writes = 0
    rejects = 0
    counter_lock = threading.Lock()

    def worker(i):
        nonlocal writes, rejects, bad_attempts, good_attempts
        kind = i % 3
        with counter_lock:
            if kind == 2:
                good_attempts += 1
            else:
                bad_attempts += 1
        try:
            if kind == 0:
                etags_svc.create_item(_chain_payload(BAD_SESSION, f"ET-STRESS-{i}"), ACTOR)
            elif kind == 1:
                completes_svc.create_item(_merge_payload(f"ET-GHOST-{i}", f"MRG-STRESS-{i}"), ACTOR)
            else:
                etags_svc.create_item(_chain_payload(OK_SESSION, f"ET-OK-{i}"), ACTOR)
            with counter_lock:
                writes += 1
        except ValueError:
            with counter_lock:
                rejects += 1

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(iterations)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # 坏令牌请求零穿透：全部被拒；健康会话请求全部成功，拦截连续零失败
    assert rejects == bad_attempts == iterations * 2 // 3
    assert writes == good_attempts == iterations // 3
    # 关键验收：坏令牌会话零摘要主行、零附页、账实齐整
    assert _count("etag_chain", "session_no=?", (BAD_SESSION,)) == 0
    rec = token_guard.reconcile()
    assert rec["balanced"] is True
    assert rec["shadow_chain_count"] == 0 and rec["shadow_merge_count"] == 0
