#!/usr/bin/env python3
"""Re-runnable end-to-end demo: offline gate verification for group entry.

It orchestrates, with the real stdlib HTTP center and the real gate-terminal
CLI (each terminal command is a fresh process opening its own SQLite file):

  1. 馆务登记场次与团体报名（普通席 8 / 轮椅位 2，线路只有一站 S）；
  2. 联网把该团该站名额分给地下闸口 G1 的终端 T1（5 普通 + 1 轮椅）；
  3. 断网期间 T1 本地分三批登记放行（先持久化再回执），重启终端后记录仍在，
     超额/改内容重送被本地拒绝，同请求重送返回原记录；
  4. 断网交班：T1 封存授权并停用；
  5. 中心在未补传时显示 已确认 0 / 离线可能占用 5+1 / 还能分配 3+1，
     并拒绝超票额的新分配；
  6. 恢复联网后故意按 封存先到 -> 两记录一批 -> 重复重送 -> 冲突重送 ->
     最后一条漏传补传 的顺序回传，中心等齐清单才结清；
  7. 结清后 5+1 为实到，余量 3+1 交给地面闸口 G2/T2 完成剩余分批进场；
  8. 中途重启中心（同一数据库）与终端进程，证明两边重启后都能接着办理；
  9. 最终账：已确认 8+2、离线占用 0、可分配 0，票额一分不多占。

Usage:
    python3 examples/demo_offline_gate.py [--port PORT] [--no-restart-center]
    ./examples/demo_offline_gate.sh
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

WORKSPACE = Path(__file__).resolve().parent.parent
STATE_DIR = Path(__file__).resolve().parent / ".offline_demo"
CENTER_DB = STATE_DIR / "center.db"
T1_DB = STATE_DIR / "term_g1_underground.db"
T2_DB = STATE_DIR / "term_g2_main.db"
CENTER_LOG = STATE_DIR / "center.log"

# Stable business ids so the transcript is easy to follow.
SESSION_TITLE = "青铜馆地下站（2030-03-11 09:00 场）"
SESSION_START = "2030-03-11T09:00:00Z"
SESSION_END = "2030-03-11T10:00:00Z"
BOOKING_ID = "book_demo_group"
G1 = "gate_underground_b1"
T1 = "term_underground_t1"
A1_KEY = "demo-auth-a1-g1"
G2 = "gate_main_entrance_2"
T2 = "term_main_t2"
A2_KEY = "demo-auth-a2-g2"

TICKET_R, TICKET_W = 8, 2
A1_QR, A1_QW = 5, 1
A2_QR, A2_QW = 3, 1


class DemoFailure(RuntimeError):
    pass


def section(title: str) -> None:
    print("\n" + "=" * 78)
    print(f"  {title}")
    print("=" * 78)


def show(payload: Any, limit: int | None = None) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    if limit and len(text) > limit:
        text = text[:limit] + "\n  ... (truncated)"
    print(text)


def pick_free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


class Center:
    def __init__(self, port: int) -> None:
        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        self.proc: subprocess.Popen | None = None
        self.log_fh = None

    def start(self) -> None:
        self.log_fh = open(CENTER_LOG, "ab")
        self.proc = subprocess.Popen(
            [sys.executable, str(WORKSPACE / "server.py"),
             "--host", "127.0.0.1", "--port", str(self.port),
             "--db", str(CENTER_DB)],
            cwd=str(WORKSPACE), stdout=self.log_fh, stderr=subprocess.STDOUT,
        )
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                status, _ = api_raw("GET", f"{self.base}/healthz")
                if status == 200:
                    print(f"[center] 已启动并就绪: {self.base} (db={CENTER_DB})")
                    return
            except OSError:
                pass
            if self.proc.poll() is not None:
                raise DemoFailure(f"中心进程提前退出，见 {CENTER_LOG}")
            time.sleep(0.2)
        raise DemoFailure("中心健康检查超时")

    def stop(self) -> None:
        if self.proc is None:
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        if self.log_fh is not None:
            self.log_fh.close()
        self.proc = None

    def restart(self) -> None:
        print("[center] 重启中心进程（同一 SQLite 文件）...")
        self.stop()
        time.sleep(0.5)
        self.start()


def api_raw(method: str, url: str, body: dict | None = None) -> tuple[int, dict]:
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8") if exc.fp else ""
        try:
            return exc.code, json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return exc.code, {"error": {"code": "bad_response", "message": raw[:500]}}


def api(center: Center, method: str, path: str, body: dict | None = None,
        expected: int | None = 200) -> dict:
    status, payload = api_raw(method, center.base + path, body)
    if expected is not None and status != expected:
        raise DemoFailure(
            f"{method} {path} 期望 {expected} 实际 {status}: "
            f"{json.dumps(payload, ensure_ascii=False)[:800]}")
    return payload


def api_expect_error(center: Center, method: str, path: str, body: dict,
                     expected_code: str, expected_status: int = 409) -> dict:
    status, payload = api_raw(method, center.base + path, body)
    err = payload.get("error", {})
    if status != expected_status or err.get("code") != expected_code:
        raise DemoFailure(
            f"{method} {path} 期望 {expected_status}/{expected_code}，"
            f"实际 {status}/{err.get('code')}: {json.dumps(payload, ensure_ascii=False)[:800]}")
    print(f"  ✓ 被拒绝: {expected_code} — {err.get('message')}")
    return payload


def term(db: Path, *args: str, expect_fail: bool = False) -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(WORKSPACE) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-m", "audioguide.gate_terminal", *args],
        cwd=str(WORKSPACE), env=env, capture_output=True, text=True, timeout=60,
    )
    out = proc.stdout.strip()
    try:
        payload = json.loads(out[out.index("{"):]) if out else {}
    except (ValueError, json.JSONDecodeError):
        payload = {}
    if expect_fail:
        if proc.returncode == 0 and not payload.get("ok") is False:
            raise DemoFailure(f"终端命令预期失败但成功: {' '.join(args)}\n{out}\n{proc.stderr}")
        return payload
    if proc.returncode != 0 or payload.get("ok") is False:
        raise DemoFailure(
            f"终端命令失败: gate_terminal {' '.join(args)}\n"
            f"rc={proc.returncode}\nstdout={out[:2000]}\nstderr={proc.stderr[:2000]}")
    return payload


def term_checkin(db: Path, auth_id: str, request_id: str, regular: int, wheelchair: int,
                 expect_fail_code: str | None = None) -> dict:
    args = ["checkin", "--db", str(db), "--auth-id", auth_id,
            "--regular", str(regular), "--wheelchair", str(wheelchair),
            "--request-id", request_id]
    if expect_fail_code:
        payload = term(db, *args, expect_fail=True)
        code = payload.get("error", {}).get("code")
        if code != expect_fail_code:
            raise DemoFailure(f"checkin {request_id} 期望失败 {expect_fail_code}，实际 {code}: {payload}")
        print(f"  ✓ 本地拒绝 {request_id}: {code}（记录未写入）")
        return payload
    result = term(db, *args)
    rel = result["release"]["release_id"]
    rem = result["remaining"]
    print(f"  · 放行 {request_id}: 普通 +{regular} / 轮椅 +{wheelchair} "
          f"→ release={rel}，本授权剩余 普通{rem['regular']} / 轮椅{rem['wheelchair']}"
          + ("（重送返回原记录）" if result.get("replayed") else ""))
    return result


def summary_group(center: Center, session_id: str, booking_id: str) -> dict:
    data = api(center, "GET", f"/api/tour/admissions/session-summary?session_id={session_id}")
    rows = [g for g in data["groups"] if g["booking_id"] == booking_id]
    if len(rows) != 1:
        raise DemoFailure(f"场次汇总中找不到团 {booking_id}: {json.dumps(data, ensure_ascii=False)[:800]}")
    return rows[0]


def print_account(g: dict, label: str) -> None:
    print(f"  [{label}] 票额 普通{g['ticket_regular']}/轮椅{g['ticket_wheelchair']} | "
          f"已确认到场 C={g['confirmed_regular']}/{g['confirmed_wheelchair']} | "
          f"离线仍可能占用 O={g['offline_pending_regular']}/{g['offline_pending_wheelchair']} | "
          f"还能分配 A={g['allocatable_regular']}/{g['allocatable_wheelchair']}")
    if (g["confirmed_regular"] + g["offline_pending_regular"] + g["allocatable_regular"]
            != g["ticket_regular"]
            or g["confirmed_wheelchair"] + g["offline_pending_wheelchair"] + g["allocatable_wheelchair"]
            != g["ticket_wheelchair"]):
        raise DemoFailure("账务恒等式 C+O+A=票额 被破坏")


def main() -> int:
    parser = argparse.ArgumentParser(description="离线验票分批进场可复跑示例")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-restart-center", action="store_true",
                        help="跳过示例中的中心重启步骤")
    args = parser.parse_args()

    if STATE_DIR.exists():
        shutil.rmtree(STATE_DIR)
    STATE_DIR.mkdir(parents=True)
    port = args.port or pick_free_port()
    center = Center(port)
    try:
        section("0. 启动中心（本地 HTTP）与全新演示数据目录")
        print(f"  工作区: {WORKSPACE}")
        print(f"  数据目录（可删除后重跑）: {STATE_DIR}")
        center.start()

        section("1. 馆务登记场次与团体报名（线路只有本站 S，票额 8 普通 + 2 轮椅）")
        sess = api(center, "POST", "/api/tour/sessions", {
            "title": SESSION_TITLE, "venue": "青铜馆（含地下入口）",
            "planned_start_at": SESSION_START, "planned_end_at": SESSION_END,
            "capacity_regular": 20, "capacity_wheelchair": 4,
        }, expected=201)
        session_id = sess["session_id"]
        print(f"  场次 S = {session_id}")
        booking = api(center, "POST", "/api/tour/bookings", {
            "booking_id": BOOKING_ID, "leader_name": "无障碍观览团·甲",
            "contact": "13800000000", "regular_count": TICKET_R,
            "wheelchair_count": TICKET_W, "route": [session_id],
            "idempotency_key": "demo-booking-1",
        }, expected=201)
        print(f"  报名号 = {booking['booking_id']}，生效线路 = {[s['session_id'] for s in booking['route']]}")

        section("2. 联网时把同一团同一站的名额分给地下闸口 G1 的指定终端 T1（5 普通 + 1 轮椅）")
        a1 = api(center, "POST", "/api/tour/admissions/authorizations", {
            "booking_id": BOOKING_ID, "session_id": session_id,
            "gate_id": G1, "gate_name": "地下一层入口闸机", "terminal_id": T1,
            "regular_quota": A1_QR, "wheelchair_quota": A1_QW,
            "idempotency_key": A1_KEY,
        }, expected=201)
        a1_id = a1["auth_id"]
        print(f"  授权 A1 = {a1_id}（{G1} / {T1}，配额 {A1_QR}+{A1_QW}）")
        replay = api(center, "POST", "/api/tour/admissions/authorizations", {
            "booking_id": BOOKING_ID, "session_id": session_id,
            "gate_id": G1, "terminal_id": T1,
            "regular_quota": A1_QR, "wheelchair_quota": A1_QW,
            "idempotency_key": A1_KEY,
        }, expected=200)
        assert replay["auth_id"] == a1_id, "发权重送必须返回原授权"
        print("  ✓ 同一次发权重送（同请求号同内容）返回原授权")
        api_expect_error(center, "POST", "/api/tour/admissions/authorizations", {
            "booking_id": BOOKING_ID, "session_id": session_id,
            "gate_id": G1, "terminal_id": T1,
            "regular_quota": 6, "wheelchair_quota": A1_QW,
            "idempotency_key": A1_KEY,
        }, "idempotency_conflict")

        print("  终端 T1 初始化并联网拉取授权（之后断网也能办）...")
        term(T1_DB, "init", "--db", str(T1_DB), "--terminal-id", T1,
             "--gate-id", G1, "--center", center.base)
        pulled = term(T1_DB, "pull", "--db", str(T1_DB), "--center", center.base,
                      "--terminal-id", T1)
        assert a1_id in pulled["auth_ids"]
        print(f"  ✓ T1 已拉取 {pulled['pulled']} 条授权并持久化到 {T1_DB.name}")

        section("3. 断网期间：T1 按报名号分三批登记放行（每条先落本地库再回执）")
        print("  （以下 checkin/status 命令不发起任何网络请求；中心即使不可达也能办理）")
        term_checkin(T1_DB, a1_id, "demo-r-001", 2, 1)
        term_checkin(T1_DB, a1_id, "demo-r-002", 2, 0)
        print("  -- 模拟终端重启：启动新进程读取同一 SQLite 文件 --")
        dash = term(T1_DB, "status", "--db", str(T1_DB))
        t1row = [a for a in dash["auths"] if a["auth_id"] == a1_id][0]
        assert (t1row["used_regular"], t1row["used_wheelchair"]) == (4, 1)
        print(f"  ✓ 重启后原记录仍在：已用 {t1row['used_regular']} 普通 / {t1row['used_wheelchair']} 轮椅，"
              f"待上传 {dash['pending_upload_records']} 条")
        r3 = term_checkin(T1_DB, a1_id, "demo-r-003", 1, 0)
        rel_r3 = r3["release"]["release_id"]
        term_checkin(T1_DB, a1_id, "demo-r-over-r", 1, 0, expect_fail_code="terminal_quota_exceeded")
        term_checkin(T1_DB, a1_id, "demo-r-over-w", 0, 1, expect_fail_code="terminal_quota_exceeded")
        term_checkin(T1_DB, a1_id, "demo-r-002", 2, 0)  # identical replay
        term_checkin(T1_DB, a1_id, "demo-r-002", 3, 0, expect_fail_code="terminal_request_conflict")

        section("4. 断网交班：T1 封存 A1 下全部放行记录并停止使用")
        sealed = term(T1_DB, "seal", "--db", str(T1_DB), "--auth-id", a1_id)["seal"]
        seal_id = sealed["seal_id"]
        print(f"  封存清单 {seal_id}: {len(sealed['release_ids'])} 条记录, "
              f"合计 普通{sealed['regular_total']} / 轮椅{sealed['wheelchair_total']}")
        resealed = term(T1_DB, "seal", "--db", str(T1_DB), "--auth-id", a1_id)["seal"]
        assert resealed["seal_id"] == seal_id
        print("  ✓ 重复封存返回同一份清单（幂等）")
        term_checkin(T1_DB, a1_id, "demo-r-after-seal", 1, 0,
                     expect_fail_code="auth_sealed")

        section("5. 中心侧视角：终端尚未补传，名额仍由旧闸口保守占用")
        g = summary_group(center, session_id, BOOKING_ID)
        print_account(g, "A1 已封存但记录未回传")
        assert (g["confirmed_regular"], g["confirmed_wheelchair"]) == (0, 0)
        assert (g["offline_pending_regular"], g["offline_pending_wheelchair"]) == (A1_QR, A1_QW)
        assert (g["allocatable_regular"], g["allocatable_wheelchair"]) == (
            TICKET_R - A1_QR, TICKET_W - A1_QW)
        print("  馆务此时想再给另一个闸口分 4 普通或 2 轮椅都会被中心拒绝：")
        api_expect_error(center, "POST", "/api/tour/admissions/authorizations", {
            "booking_id": BOOKING_ID, "session_id": session_id,
            "gate_id": "gate_g3_try", "terminal_id": "term_t3_try",
            "regular_quota": 4, "wheelchair_quota": 0, "idempotency_key": "demo-auth-try-r"},
            "admission_quota_exceeded")
        api_expect_error(center, "POST", "/api/tour/admissions/authorizations", {
            "booking_id": BOOKING_ID, "session_id": session_id,
            "gate_id": "gate_g4_try", "terminal_id": "term_t4_try",
            "regular_quota": 0, "wheelchair_quota": 2, "idempotency_key": "demo-auth-try-w"},
            "admission_quota_exceeded")

        section("6. 恢复联网补传：乱序、分批、重送、冲突重送、漏传补齐")
        print("  6.1 先上传退班封存确认（此时一条记录都还没到，中心不能办结）")
        push_seal = term(T1_DB, "push-seal", "--db", str(T1_DB), "--center", center.base,
                         "--terminal-id", T1, "--auth-id", a1_id)["response"]
        assert push_seal["settlement"]["settled"] is False
        assert push_seal["settlement"]["reason"] == "waiting_records"
        print(f"  ✓ 中心已收到封存 {seal_id}，等待 {push_seal['settlement']['expected_record_count']} 条退班前记录")

        print("  6.2 分批回传：每批 2 条，先只发第一批（r-001、r-002）")
        batch1 = term(T1_DB, "push-records", "--db", str(T1_DB), "--center", center.base,
                      "--terminal-id", T1, "--batch-size", "2", "--max-batches", "1")
        assert batch1["records_sent"] == 2
        g = summary_group(center, session_id, BOOKING_ID)
        print_account(g, "第一批 2 条已到中心")
        assert (g["confirmed_regular"], g["confirmed_wheelchair"]) == (4, 1)
        auth_view = api(center, "GET", f"/api/tour/admissions/authorizations/{a1_id}")
        assert auth_view["settlement"]["missing_release_ids"] == [rel_r3]
        print(f"  ✓ 中心指出还缺最后一条: {rel_r3}")

        print("  6.3 重送第一批（--all）：中心按 release_id 去重，不重复计数")
        dup = term(T1_DB, "push-records", "--db", str(T1_DB), "--center", center.base,
                   "--terminal-id", T1, "--all", "--batch-size", "2", "--max-batches", "1")
        assert dup["reports"][0]["duplicates"] == 2
        print("  ✓ 2 条均为 duplicate，已确认到场仍是 4/1")

        print("  6.4 冲突重送：把 r-001 同 release_id 的普通人数从 2 改成 3 再发")
        local_records = term(T1_DB, "records", "--db", str(T1_DB))["records"]
        r1_local = next(r for r in local_records if r["request_id"] == "demo-r-001")
        bad = dict(r1_local)
        bad["regular_count"] = 3
        st, payload = api_raw("POST",
                              f"{center.base}/api/tour/terminals/{T1}/records",
                              {"terminal_id": T1, "records": [bad]})
        assert st == 409 and payload["error"]["code"] == "admission_record_conflict", payload
        print(f"  ✓ 中心识别冲突重送并保留原记录: {payload['error']['code']}")
        auth_view = api(center, "GET", f"/api/tour/admissions/authorizations/{a1_id}")
        assert (auth_view["released_regular"], auth_view["released_wheelchair"]) == (4, 1)

        print("  6.5 漏传的最后一条 r-003 补传 -> 清单齐了，中心自动结清 A1")
        last = term(T1_DB, "push-records", "--db", str(T1_DB), "--center", center.base,
                    "--terminal-id", T1)
        settle = last["reports"][0]["settlements"][0]
        assert settle["settled"] is True, settle
        print(f"  ✓ A1 结清: 实到 {settle['summary']['confirmed_regular']} 普通 / "
              f"{settle['summary']['confirmed_wheelchair']} 轮椅，"
              f"record_count={settle['summary']['record_count']}")
        seal_replay = term(T1_DB, "push-seal", "--db", str(T1_DB), "--center", center.base,
                           "--terminal-id", T1, "--auth-id", a1_id)["response"]
        assert seal_replay["replayed"] is True
        g = summary_group(center, session_id, BOOKING_ID)
        print_account(g, "A1 结清后")
        assert (g["confirmed_regular"], g["confirmed_wheelchair"]) == (A1_QR, A1_QW)
        assert (g["offline_pending_regular"], g["offline_pending_wheelchair"]) == (0, 0)
        assert (g["allocatable_regular"], g["allocatable_wheelchair"]) == (
            TICKET_R - A1_QR, TICKET_W - A1_QW)

        section("7. 结清后的余量交给另一个入口：地面主闸口 G2/T2 领取 3 普通 + 1 轮椅")
        a2 = api(center, "POST", "/api/tour/admissions/authorizations", {
            "booking_id": BOOKING_ID, "session_id": session_id,
            "gate_id": G2, "gate_name": "地面主入口闸机", "terminal_id": T2,
            "regular_quota": A2_QR, "wheelchair_quota": A2_QW,
            "idempotency_key": A2_KEY,
        }, expected=201)
        a2_id = a2["auth_id"]
        print(f"  授权 A2 = {a2_id}（{G2} / {T2}，配额 {A2_QR}+{A2_QW} = A1 实到之外的余量）")
        term(T2_DB, "init", "--db", str(T2_DB), "--terminal-id", T2,
             "--gate-id", G2, "--center", center.base)
        pulled2 = term(T2_DB, "pull", "--db", str(T2_DB), "--center", center.base,
                       "--terminal-id", T2)
        assert a2_id in pulled2["auth_ids"]
        term_checkin(T2_DB, a2_id, "demo-g2-1", 2, 1)
        term_checkin(T2_DB, a2_id, "demo-g2-2", 1, 0)
        dash2 = term(T2_DB, "status", "--db", str(T2_DB))
        t2row = [a for a in dash2["auths"] if a["auth_id"] == a2_id][0]
        assert (t2row["used_regular"], t2row["used_wheelchair"]) == (3, 1)
        print("  ✓ T2 分两批完成余量 3+1 的进场登记")
        term(T2_DB, "seal", "--db", str(T2_DB), "--auth-id", a2_id)

        if not args.no_restart_center:
            section("8. 重启中心（同库）与终端新进程：接着办理，账目不丢")
            center.restart()
            g = summary_group(center, session_id, BOOKING_ID)
            print_account(g, "中心重启后、T2 补传前（A2 仍按全额保守占用）")
            assert (g["confirmed_regular"], g["confirmed_wheelchair"]) == (5, 1)
            assert (g["offline_pending_regular"], g["offline_pending_wheelchair"]) == (3, 1)
            assert (g["allocatable_regular"], g["allocatable_wheelchair"]) == (0, 0)
            a1_after = api(center, "GET", f"/api/tour/admissions/authorizations/{a1_id}")
            assert a1_after["status"] == "settled"
            assert (a1_after["released_regular"], a1_after["released_wheelchair"]) == (5, 1)
            print("  ✓ A1 结清状态与 5+1 实到记录在中心重启后仍在")
            # T2 的每条 CLI 调用都是新进程；这里再查一次本地台账证明重启续用。
            dash2b = term(T2_DB, "status", "--db", str(T2_DB))
            t2rowb = [a for a in dash2b["auths"] if a["auth_id"] == a2_id][0]
            assert (t2rowb["used_regular"], t2rowb["used_wheelchair"]) == (3, 1)
            assert bool(t2rowb["sealed"])
            print("  ✓ T2 终端进程重启后本地 3+1 放行记录与封存状态仍在")

            print("  T2 恢复联网后执行 sync（记录分批 + 封存确认 + 拉取状态）...")
            sync_report = term(T2_DB, "sync", "--db", str(T2_DB), "--center", center.base,
                               "--terminal-id", T2, "--batch-size", "10")
            assert sync_report["ok"] is True, json.dumps(sync_report, ensure_ascii=False)
            seal_stage = sync_report["stages"]["seals"][0]
            assert seal_stage["settlement"]["settled"] is True, seal_stage
            print(f"  ✓ T2 sync 完成，A2 结清: {seal_stage['settlement']['summary']}")

        section("9. 最终场次账目：同一团同一站 8+2 票额全部闭环")
        g = summary_group(center, session_id, BOOKING_ID)
        print_account(g, "全部结清")
        assert (g["confirmed_regular"], g["confirmed_wheelchair"]) == (TICKET_R, TICKET_W)
        assert (g["offline_pending_regular"], g["offline_pending_wheelchair"]) == (0, 0)
        assert (g["allocatable_regular"], g["allocatable_wheelchair"]) == (0, 0)
        ledger = api(center, "GET", f"/api/tour/admissions/bookings/{BOOKING_ID}/ledger")
        print(f"  验票台账保全: 授权 {len(ledger['authorizations'])} 条，"
              f"放行记录 {ledger['record_count']} 条（退订/换场不会删除）")
        show({
            "session_id": session_id,
            "booking_id": BOOKING_ID,
            "authorizations": [
                {"auth_id": a["auth_id"], "gate_id": a["gate_id"], "terminal_id": a["terminal_id"],
                 "quota": [a["regular_quota"], a["wheelchair_quota"]],
                 "released_at_center": [a["released_regular"], a["released_wheelchair"]],
                 "status": a["status"]}
                for a in g["auths"]
            ],
        })

        section("示例完成 ✓")
        print("  已演示：分批进场 / 断网本地持久化与交班封存 / 乱序·重送·冲突·漏传补传 /")
        print("          结清后余量交给第二个闸口 / 中心与终端重启续办 / 票额恒等式不超额。")
        print(f"  可复跑：./examples/demo_offline_gate.sh  （每次先清空 {STATE_DIR.name}/）")
        print(f"  保留的现场数据：{STATE_DIR}（center.db、term_g1_underground.db、term_g2_main.db、center.log）")
        return 0
    except DemoFailure as exc:
        print(f"\n[DEMO FAILED] {exc}", file=sys.stderr)
        if CENTER_LOG.exists():
            print("---- center.log tail ----")
            print("\n".join(CENTER_LOG.read_text(errors="replace").splitlines()[-30:]))
        return 1
    finally:
        center.stop()


if __name__ == "__main__":
    raise SystemExit(main())
