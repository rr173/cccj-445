#!/usr/bin/env python3
"""Re-runnable end-to-end demo: cross-desk hearing-receiver borrow/return.

The script drives the REAL stdlib HTTP backend (a fresh server subprocess
on a random port, state under examples/.receiver_demo/) through the whole
story from the task brief:

  * 东馆(E) 领机、西馆(W) 还机的跨台流转；馆务登记序列号/功能/所在台；
  * 每个预约绑定有效报名号，功能集合必须由同一台设备全部满足；
  * 供给不足时按首次登记先后做优先级贪心：更早的预约逐个保住，
    看板显示「可安排 / 待协调」，只有可安排的预约带预计设备流转；
  * 现场扫码的全局保护：扫错序列号会挤掉其他可安排预约时拒绝发放，
    换一台再扫成功；
  * 交接单号原样重送返回原结果，改内容重送 409；同设备并发扫码只成一笔；
  * 提前还 / 还到别的台都如实记录并立即重算安排；逾期未还设备退出安排；
  * 工作人员撤销未取机预约；报名退订级联撤销该团未取机预约，
    但已发出的借出记录保留且仍可归还；
  * 时间跨过开始/结束/截止点后按同一规则重判（演示用每请求 now 时钟，
    并发小段使用真实时钟）；
  * 中途重启中心进程（同一 SQLite），预约与未归还记录继续有效。

Usage:
    python3 examples/demo_receivers.py [--port PORT] [--no-restart]
    ./examples/demo_receivers.sh
"""

from __future__ import annotations

import argparse
import json
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

WORKSPACE = Path(__file__).resolve().parent.parent
STATE_DIR = Path(__file__).resolve().parent / ".receiver_demo"
CENTER_DB = STATE_DIR / "center.db"
CENTER_LOG = STATE_DIR / "center.log"

# Simulated operational clock for the deterministic cross-desk story.
T0 = "2030-03-10T08:30:00Z"
T_CANCEL = "2030-03-10T08:45:00Z"
T_START = "2030-03-10T09:00:00Z"
T_0930 = "2030-03-10T09:30:00Z"
T_0931 = "2030-03-10T09:31:00Z"
T_0955 = "2030-03-10T09:55:00Z"
T_1000 = "2030-03-10T10:00:00Z"
T_1005 = "2030-03-10T10:05:00Z"
T_1010 = "2030-03-10T10:10:00Z"
T_1040 = "2030-03-10T10:40:00Z"
T_1031 = "2030-03-10T10:31:00Z"
T_1105 = "2030-03-10T11:05:00Z"
T_1130 = "2030-03-10T11:30:00Z"

DESK_E, DESK_W, DESK_N, DESK_CONC = "desk_east", "desk_west", "desk_north", "desk_conc"


class DemoFailure(RuntimeError):
    pass


def section(title: str) -> None:
    print("\n" + "=" * 84)
    print(f"  {title}")
    print("=" * 84)


def show(payload: Any, limit: int | None = 2400) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    if limit and len(text) > limit:
        text = text[:limit] + "\n  ... (truncated)"
    print(text)


def check(cond: bool, message: str) -> None:
    if not cond:
        raise DemoFailure(f"断言失败: {message}")
    print(f"  ✓ {message}")


def pick_free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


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
        self.log_fh = None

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
            f"{json.dumps(payload, ensure_ascii=False)[:1000]}")
    return payload


def api_get(center: Center, path: str, now: str | None = None, expected: int = 200) -> dict:
    if now:
        path += ("&" if "?" in path else "?") + "now=" + quote(now, safe="")
    return api(center, "GET", path, expected=expected)


def api_expect_error(center: Center, method: str, path: str, body: dict,
                     expected_code: str, expected_status: int = 409) -> dict:
    status, payload = api_raw(method, center.base + path, body)
    err = payload.get("error", {}) if isinstance(payload, dict) else {}
    if status != expected_status or err.get("code") != expected_code:
        raise DemoFailure(
            f"{method} {path} 期望 {expected_status}/{expected_code}，"
            f"实际 {status}/{err.get('code')}: {json.dumps(payload, ensure_ascii=False)[:1000]}")
    print(f"  ✓ 被拒绝: {expected_code} — {err.get('message')}")
    return payload


def board_map(center: Center, now: str) -> dict[str, dict]:
    board = api_get(center, "/api/tour/receivers/board", now=now)
    return {r["reservation_id"]: r for r in board["reservations"]}, board


def flow_label(flow: dict | None) -> str:
    if not flow:
        return "(无可行流转)"
    return (f"→ {flow['serial_no']} {flow['pickup_desk_id']} "
            f"{flow['pickup_at'][11:16]}→{flow['return_desk_id']} {flow['return_at'][11:16]}")


def main() -> int:
    parser = argparse.ArgumentParser(description="跨服务台助听接收机借还可复跑示例")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-restart", action="store_true", help="跳过中心重启段落")
    args = parser.parse_args()

    if STATE_DIR.exists():
        shutil.rmtree(STATE_DIR)
    STATE_DIR.mkdir(parents=True)
    port = args.port or pick_free_port()
    center = Center(port)
    try:
        section("0. 启动本地 HTTP 中心（全新演示目录，可随时删除 .receiver_demo 重跑）")
        print(f"  工作区: {WORKSPACE}")
        print(f"  数据目录: {STATE_DIR}")
        center.start()

        section("1. 馆务登记三个服务台：东馆 E（领机）、西馆 W（就近还）、北馆 N（安全拦截小场景）")
        for did, name in [(DESK_E, "东馆助听服务台"), (DESK_W, "西馆助听服务台"),
                          (DESK_N, "北馆服务台"), (DESK_CONC, "并发测试台")]:
            api(center, "POST", "/api/tour/receivers/desks",
                {"desk_id": did, "name": name}, expected=201)
        print("  desks:", [d["desk_id"] for d in api(center, "GET", "/api/tour/receivers/desks")["desks"]])

        section("2. 既有导览后端登记场次与 9 个有效报名号（设备预约必须绑定有效报名号）")
        sess = api(center, "POST", "/api/tour/sessions", {
            "session_id": "tsess_rx_demo", "title": "跨馆导览日（东馆进西馆出）",
            "planned_start_at": "2030-03-10T08:00:00Z", "planned_end_at": "2030-03-10T20:00:00Z",
            "capacity_regular": 100, "capacity_wheelchair": 20}, expected=201)
        print(f"  讲解场次 = {sess['session_id']}")
        booking_ids = [f"book_rx_{name}" for name in
                       ("a", "b", "c", "d", "e", "h", "c1", "c2", "i", "conc")]
        for bid in booking_ids:
            api(center, "POST", "/api/tour/bookings", {
                "booking_id": bid, "leader_name": f"导览团 {bid[-2:]}",
                "contact": "13800000000", "regular_count": 1, "wheelchair_count": 0,
                "route": ["tsess_rx_demo"], "idempotency_key": f"demo-booking-{bid}"}, expected=201)
        check(len(booking_ids) == 10, "10 个报名号均登记成功")

        section("3. 馆务登记设备序列号、支持功能与当前所在服务台")
        devices = [
            ("RX-E01", ["fm", "loop"], DESK_E, "东馆主力环路机（双功能）"),
            ("RX-E02", ["fm", "bluetooth"], DESK_E, "东馆蓝牙机"),
            ("RX-E03", ["fm"], DESK_E, "东馆基础调频机"),
            ("RX-W01", ["fm", "loop", "bluetooth"], DESK_W, "西馆多功能机"),
            ("RX-N1", ["fm", "loop"], DESK_N, "北馆环路机（唯一 loop）"),
            ("RX-N2", ["fm"], DESK_N, "北馆基础机"),
            ("RX-CONC", [], DESK_CONC, "并发扫码测试机（无功能要求）"),
        ]
        for serial, feats, desk, note in devices:
            api(center, "POST", "/api/tour/receivers/devices",
                {"serial_no": serial, "features": feats, "desk_id": desk, "note": note}, expected=201)
        check(api(center, "GET", "/api/tour/receivers/devices?feature=loop")["count"] == 3,
              "支持 loop 的设备共 3 台（RX-E01/RX-W01/RX-N1）")

        section("4. 登记 8 个设备预约（时间由馆务登记；联合换场不会改这些时段）—— 模拟时钟 08:30")
        reservations = [
            ("demo_r1", "book_rx_a", ["fm", "loop"], DESK_E, DESK_W,
             "2030-03-10T09:00:00Z", "2030-03-10T10:00:00Z"),
            ("demo_r2", "book_rx_b", ["fm"], DESK_W, DESK_E,
             "2030-03-10T10:00:00Z", "2030-03-10T11:00:00Z"),
            ("demo_r3", "book_rx_c", ["fm", "bluetooth"], DESK_E, DESK_W,
             "2030-03-10T09:30:00Z", "2030-03-10T10:30:00Z"),
            ("demo_r4", "book_rx_d", ["loop"], DESK_E, DESK_W,
             "2030-03-10T09:00:00Z", "2030-03-10T10:30:00Z"),
            ("demo_r5", "book_rx_e", ["fm"], DESK_E, DESK_W,
             "2030-03-10T09:00:00Z", "2030-03-10T10:00:00Z"),
            ("demo_n1", "book_rx_c1", ["fm"], DESK_N, DESK_N,
             "2030-03-10T09:00:00Z", "2030-03-10T10:00:00Z"),
            ("demo_n2", "book_rx_c2", ["fm", "loop"], DESK_N, DESK_N,
             "2030-03-10T09:00:00Z", "2030-03-10T10:00:00Z"),
            ("demo_r7", "book_rx_h", ["fm"], DESK_E, DESK_W,
             "2030-03-10T11:00:00Z", "2030-03-10T12:00:00Z"),
        ]
        for rid, bid, feats, pk, rk, start, end in reservations:
            api(center, "POST", "/api/tour/receivers/reservations", {
                "reservation_id": rid, "booking_id": bid, "features": feats,
                "pickup_desk_id": pk, "return_desk_id": rk,
                "start_at": start, "end_at": end, "now_at": T0}, expected=201)

        rmap, board = board_map(center, T0)
        print("  08:30 馆务看板（按首次登记优先级求解）:")
        for rid in [r[0] for r in reservations]:
            item = rmap[rid]
            print(f"    {rid:9s} {item['arrangement_text']}  {flow_label(item.get('predicted_flow'))}")
        check(rmap["demo_r1"]["arrangement"] == "arrangeable", "更早的 demo_r1 判为可安排")
        check(rmap["demo_r1"]["predicted_flow"]["serial_no"] == "RX-E01",
              "demo_r1（fm+loop 同一台）唯一由东馆 RX-E01 满足")
        check(rmap["demo_r2"]["arrangement"] == "arrangeable", "demo_r2 可安排")
        check(rmap["demo_r2"]["predicted_flow"]["serial_no"] == "RX-E01",
              "demo_r2 预计接续 RX-E01：R1 约定 10:00 到西馆，R2 恰在西馆 10:00 起借")
        check(rmap["demo_r3"]["predicted_flow"]["serial_no"] == "RX-E02", "demo_r3 由东馆蓝牙机 RX-E02 满足")
        check(rmap["demo_n1"]["predicted_flow"]["serial_no"] == "RX-N2",
              "北馆对中基础预约 n1 分到 RX-N2")
        check(rmap["demo_n2"]["predicted_flow"]["serial_no"] == "RX-N1",
              "北馆双功能预约 n2 保住唯一 loop 机 RX-N1（优先级求解的全局 witness）")
        check(rmap["demo_r4"]["arrangement"] == "pending_coordination",
              "供给不足：更晚登记、同窗竞争东馆 loop 机的 demo_r4 判为待协调")
        check(rmap["demo_r4"]["predicted_flow"] is None, "待协调预约不提供预计设备流转")
        check(board["arrangement_counts"]["arrangeable"] == 7
              and board["arrangement_counts"]["pending_coordination"] == 1,
              "看板计数 7 可安排 / 1 待协调")

        section("5. 撤销与退订级联：馆务撤销 demo_r5；报名 book_rx_h 退订撤销 demo_r7（均未取机）")
        canc = api(center, "POST", "/api/tour/receivers/reservations/demo_r5/cancel",
                   {"reason": "团队改由西馆直接领取", "now_at": T_CANCEL}, expected=200)
        check(canc["status"] == "cancelled" and "staff_cancelled" in canc["cancel_reason"],
              "工作人员撤销未取机预约 demo_r5 成功")
        api(center, "POST", "/api/tour/bookings/book_rx_h/cancel",
            {"reason": "报名退订（行程取消）"}, expected=200)
        r7 = api_get(center, "/api/tour/receivers/reservations/demo_r7", now=T_CANCEL)
        check(r7["status"] == "cancelled" and r7["cancel_reason"] == "booking_cancelled",
              "报名退订在同一规则下级联撤销该团未取机预约 demo_r7")
        check(api_get(center, "/api/tour/bookings/book_rx_h")["status"] == "cancelled",
              "报名号 book_rx_h 已为 cancelled")

        section("6. 现场扫码全局保护（北馆小场景）：扫错序列号会挤掉其他可安排预约 → 拒绝，换一台再扫")
        trap = api_expect_error(center, "POST", "/api/tour/receivers/issue", {
            "handover_no": "HO_DEMO_N_BAD", "reservation_id": "demo_n1",
            "serial_no": "RX-N1", "now_at": T_START}, "issue_would_break_arrangement")
        check(trap["error"]["details"]["lost_reservation_ids"] == ["demo_n2"],
              "拒绝详情指出会失去安排的是 demo_n2")
        st, _ = api_raw("GET", center.base + "/api/tour/receivers/handovers/HO_DEMO_N_BAD")
        check(st == 404, "被拒绝的发放没有生成交接单")
        n1dev = api(center, "GET", "/api/tour/receivers/devices/RX-N1")
        check(n1dev["status"] == "available" and n1dev["location"]["kind"] == "at_desk",
              "被拒扫描后 RX-N1 仍在北馆、仍空闲")
        hn1 = api(center, "POST", "/api/tour/receivers/issue", {
            "handover_no": "HO_DEMO_N1", "reservation_id": "demo_n1",
            "serial_no": "RX-N2", "now_at": T_START}, expected=201)
        check(hn1["handover_no"] == "HO_DEMO_N1" and hn1["status"] == "open",
              "换扫符合功能且不影响他人的 RX-N2 → 发放成功")
        hn2 = api(center, "POST", "/api/tour/receivers/issue", {
            "handover_no": "HO_DEMO_N2", "reservation_id": "demo_n2",
            "serial_no": "RX-N1", "now_at": T_START}, expected=201)
        check(hn2["serial_no"] == "RX-N1", "demo_n2 扫描唯一 loop 机 RX-N1 → 发放成功")

        section("7. 东馆主链发放 demo_r1（RX-E01）；交接单号幂等与改内容冲突")
        h1 = api(center, "POST", "/api/tour/receivers/issue", {
            "handover_no": "HO_DEMO_E1", "reservation_id": "demo_r1",
            "serial_no": "RX-E01", "operator": "东馆台员·小周", "now_at": T_START}, expected=201)
        check(h1["status"] == "open" and h1["issued_at"] == T_START, "HO_DEMO_E1 借出成立")
        replay = api(center, "POST", "/api/tour/receivers/issue", {
            "handover_no": "HO_DEMO_E1", "reservation_id": "demo_r1",
            "serial_no": "RX-E01", "operator": "东馆台员·小周", "now_at": T_START}, expected=200)
        check(replay.get("replayed") is True and replay["loan_id"] == h1["loan_id"],
              "同一交接单号原样重送 → 返回原结果（replayed=true）")
        api_expect_error(center, "POST", "/api/tour/receivers/issue", {
            "handover_no": "HO_DEMO_E1", "reservation_id": "demo_r1",
            "serial_no": "RX-E02", "operator": "东馆台员·小周", "now_at": T_START},
            "handover_conflict")
        api_expect_error(center, "POST", "/api/tour/receivers/issue", {
            "handover_no": "HO_DEMO_R4_TRY", "reservation_id": "demo_r4",
            "serial_no": "RX-E01", "now_at": "2030-03-10T09:05:00Z"},
            "reservation_not_arrangeable")
        api_expect_error(center, "POST", "/api/tour/receivers/issue", {
            "handover_no": "HO_DEMO_E1_AGAIN", "reservation_id": "demo_r1",
            "serial_no": "RX-E01", "now_at": "2030-03-10T09:05:00Z"},
            "reservation_already_issued")

        section("8. 09:30 demo_r3 扫码：功能不符 / 不在取机台 先被拒，换 RX-E02 成功；09:31 提前扫 r2 被时间窗拒绝")
        api_expect_error(center, "POST", "/api/tour/receivers/issue", {
            "handover_no": "HO_DEMO_R3_FEAT", "reservation_id": "demo_r3",
            "serial_no": "RX-E03", "now_at": T_0930}, "device_feature_mismatch")
        api_expect_error(center, "POST", "/api/tour/receivers/issue", {
            "handover_no": "HO_DEMO_R3_DESK", "reservation_id": "demo_r3",
            "serial_no": "RX-W01", "now_at": T_0930}, "device_not_at_pickup_desk")
        h3 = api(center, "POST", "/api/tour/receivers/issue", {
            "handover_no": "HO_DEMO_E3", "reservation_id": "demo_r3",
            "serial_no": "RX-E02", "operator": "东馆台员·小周", "now_at": T_0930}, expected=201)
        check(h3["serial_no"] == "RX-E02", "demo_r3 + RX-E02 发放成功")
        api_expect_error(center, "POST", "/api/tour/receivers/issue", {
            "handover_no": "HO_DEMO_R2_EARLY", "reservation_id": "demo_r2",
            "serial_no": "RX-W01", "now_at": T_0931}, "outside_pickup_window")

        section("9. 09:55 demo_r1 提前在西馆归还 RX-E01（约定还机台就是西馆，早 5 分钟）")
        ret1 = api(center, "POST", "/api/tour/receivers/handovers/HO_DEMO_E1/return", {
            "desk_id": DESK_W, "returned_at": T_0955, "note": "团队提前结束参观", "now_at": T_0955}, expected=200)
        check(ret1["status"] == "returned" and ret1["actual_return_desk_id"] == DESK_W
              and ret1["returned_at"] == T_0955, "归还记录序列号+实际台+实际时间")
        e01 = api(center, "GET", "/api/tour/receivers/devices/RX-E01")
        check(e01["status"] == "available" and e01["location"]["kind"] == "at_desk"
              and e01["location"]["desk_id"] == DESK_W,
              "实物查询：RX-E01 现在确实在西馆台（与预约安排是两套视图）")

        section("10. 10:00 demo_r2 已到开始时间，在西馆扫到刚归还的同一台 RX-E01 —— 跨台接力成立")
        r2 = api_get(center, "/api/tour/receivers/reservations/demo_r2", now=T_1000)
        check(r2["arrangement"] == "arrangeable"
              and r2["predicted_flow"]["serial_no"] == "RX-E01"
              and r2["predicted_flow"]["source"]["kind"] == "device_location"
              and r2["predicted_flow"]["source"]["available_at"] == T_0955,
              "10:00 重判：demo_r2 可安排，流转锚点是 RX-E01 09:55 实到西馆")
        h2 = api(center, "POST", "/api/tour/receivers/issue", {
            "handover_no": "HO_DEMO_E2", "reservation_id": "demo_r2",
            "serial_no": "RX-E01", "operator": "西馆台员·小吴", "now_at": T_1000}, expected=201)
        check(h2["pickup_desk_id"] == DESK_W, "HO_DEMO_E2 在西馆发出 RX-E01（同一台设备全程同一台）")
        e01b = api(center, "GET", "/api/tour/receivers/devices/RX-E01")
        check(e01b["location"]["kind"] == "with_borrower"
              and e01b["location"]["booking_id"] == "book_rx_b"
              and e01b["location"]["handover_no"] == "HO_DEMO_E2",
              "设备查询区分实物所在：当前借给 book_rx_b / 交接单 HO_DEMO_E2")

        section("11. 逾期未还退出安排、归还触发重判；还到别的台也照记；demo_r4 到点失效")
        # 北馆 N2 的 RX-N1（HO_DEMO_N2）约定 10:00 还，10:05 仍未还。
        api(center, "POST", "/api/tour/receivers/handovers/HO_DEMO_N1/return",
            {"desk_id": DESK_N, "returned_at": T_1005, "now_at": T_1005}, expected=200)
        api(center, "POST", "/api/tour/receivers/reservations", {
            "reservation_id": "demo_n3", "booking_id": "book_rx_i", "features": ["fm", "loop"],
            "pickup_desk_id": DESK_N, "return_desk_id": DESK_N,
            "start_at": "2030-03-10T10:05:00Z", "end_at": "2030-03-10T11:30:00Z", "now_at": T_1005},
            expected=201)
        n3_pending = api_get(center, "/api/tour/receivers/reservations/demo_n3", now=T_1005)
        check(n3_pending["arrangement"] == "pending_coordination",
              "RX-N1 过约定结束仍未还 → 退出安排，新 loop 预约 n3 待协调")
        api(center, "POST", "/api/tour/receivers/handovers/HO_DEMO_N2/return", {
            "desk_id": DESK_N, "returned_at": T_1010, "now_at": T_1010}, expected=200)
        n3_ok = api_get(center, "/api/tour/receivers/reservations/demo_n3", now=T_1010)
        check(n3_ok["arrangement"] == "arrangeable"
              and n3_ok["predicted_flow"]["serial_no"] == "RX-N1",
              "10:10 实际归还后按同一规则重判：n3 恢复可安排并指向 RX-N1")
        hn3 = api(center, "POST", "/api/tour/receivers/issue", {
            "handover_no": "HO_DEMO_N3", "reservation_id": "demo_n3",
            "serial_no": "RX-N1", "now_at": T_1010}, expected=201)
        check(hn3["status"] == "open", "n3 借出 RX-N1（此笔保持未归还，用于重启验证）")

        # demo_r3 约定还西馆 W，实际 10:40 还到东馆 E（别的台）——无条件记录。
        ret3 = api(center, "POST", "/api/tour/receivers/handovers/HO_DEMO_E3/return", {
            "desk_id": DESK_E, "returned_at": T_1040, "note": "观众从东馆出口离开，就近还到东馆台",
            "now_at": T_1040}, expected=200)
        check(ret3["actual_return_desk_id"] == DESK_E
              and ret3["return_desk_id"] == DESK_W,
              "跨台归还如实记录：约定还西馆，实还东馆（即使影响后续流转也照记）")
        r4 = api_get(center, "/api/tour/receivers/reservations/demo_r4", now=T_1031)
        check(r4["status"] == "expired", "未取机的 demo_r4 到约定结束 10:30 失效")

        # demo_r2 11:05 归还到约定的东馆台。
        ret2 = api(center, "POST", "/api/tour/receivers/returns", {
            "serial_no": "RX-E01", "desk_id": DESK_E, "returned_at": T_1105, "now_at": T_1105},
            expected=200)
        check(ret2["handover_no"] == "HO_DEMO_E2" and ret2["status"] == "returned",
              "按序列号归还 RX-E01（实际东馆 11:05），HO_DEMO_E2 闭环")

        section("12. 同一台设备并发扫码：16 个线程同时扫 RX-CONC（同一预约），只办成一笔借出")
        now_real = datetime.now(timezone.utc)
        conc_start = iso(now_real - timedelta(minutes=2))
        conc_end = iso(now_real + timedelta(hours=2))
        api(center, "POST", "/api/tour/receivers/reservations", {
            "reservation_id": "demo_conc", "booking_id": "book_rx_conc", "features": [],
            "pickup_desk_id": DESK_CONC, "return_desk_id": DESK_CONC,
            "start_at": conc_start, "end_at": conc_end}, expected=201)
        barrier = threading.Barrier(16)
        conc_results: list[tuple[int, str | None]] = []
        conc_lock = threading.Lock()

        def conc_scan(i: int) -> None:
            barrier.wait()
            status, payload = api_raw("POST", center.base + "/api/tour/receivers/issue", {
                "handover_no": f"HO_DEMO_CONC_{i:02d}", "reservation_id": "demo_conc",
                "serial_no": "RX-CONC"})
            code = payload.get("error", {}).get("code") if isinstance(payload, dict) else None
            with conc_lock:
                conc_results.append((status, code))

        threads = [threading.Thread(target=conc_scan, args=(i,)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        winners = [r for r in conc_results if r[0] == 201]
        check(len(winners) == 1, f"16 路并发恰好 1 笔借出（实际成功 {len(winners)}）")
        check(all(status < 500 for status, _ in conc_results), "并发请求无 5xx")
        conc_open = api(center, "GET", "/api/tour/receivers/handovers?serial_no=RX-CONC&status=open")
        check(conc_open["count"] == 1, "RX-CONC 在库中恰好有一条未归还交接记录")
        conc_ho = conc_open["handovers"][0]["handover_no"]
        print(f"  · 并发胜出交接单: {conc_ho}；其余请求均被业务规则拒绝（预约已发出/设备已借出）")

        if not args.no_restart:
            section("13. 重启中心进程（同一 SQLite 文件）：预约与未归还记录继续有效，重启后可继续归还")
            center.restart()
            persisted = api(center, "GET", "/api/tour/receivers/handovers/HO_DEMO_N3")
            check(persisted["status"] == "open" and persisted["serial_no"] == "RX-N1",
                  "重启后 HO_DEMO_N3 未归还记录仍在")
            e1_after = api(center, "GET", "/api/tour/receivers/handovers/HO_DEMO_E1")
            check(e1_after["status"] == "returned" and e1_after["return_record"]["desk_id"] == DESK_W,
                  "重启后已闭环的跨台归还记录与归还凭单仍在")
            r1_after = api(center, "GET", "/api/tour/receivers/reservations/demo_r1")
            check(r1_after["status"] == "returned", "重启后预约状态仍为 returned")
            n1dev_after = api(center, "GET", "/api/tour/receivers/devices/RX-N1")
            check(n1dev_after["location"]["kind"] == "with_borrower"
                  and n1dev_after["location"]["handover_no"] == "HO_DEMO_N3",
                  "重启后设备实物视图仍指向当前借给的预约/交接单")
            ret_n3 = api(center, "POST", "/api/tour/receivers/handovers/HO_DEMO_N3/return", {
                "desk_id": DESK_N, "returned_at": T_1130, "now_at": T_1130}, expected=200)
            check(ret_n3["status"] == "returned", "重启后完成 HO_DEMO_N3 的归还")
            api(center, "POST", "/api/tour/receivers/returns",
                {"serial_no": "RX-CONC", "desk_id": DESK_CONC}, expected=200)
        else:
            print("\n[skip] --no-restart：跳过中心重启段落（HO_DEMO_N3 与并发单保持未归还）")

        section("14. 最终台账：全部交接闭环，看板与记录可查")
        open_hos = api(center, "GET", "/api/tour/receivers/handovers?status=open")
        all_hos = api(center, "GET", "/api/tour/receivers/handovers")
        returns = api(center, "GET", "/api/tour/receivers/handovers?status=returned")
        print(f"  交接单总数={all_hos['count']}，已归还={returns['count']}，未归还={open_hos['count']}")
        if not args.no_restart:
            check(open_hos["count"] == 0, "所有借出记录均已实际归还闭环")
        final_board = api_get(center, "/api/tour/receivers/board", now=T_1130)
        print("  最终安排计数:", json.dumps(final_board["arrangement_counts"], ensure_ascii=False))
        print("  设备实物位置:")
        for d in final_board["devices"]:
            loc = d["location"]
            where = loc["desk_id"] if loc["kind"] == "at_desk" else f"借给 {loc['booking_id']} / {loc['handover_no']}"
            print(f"    {d['serial_no']:9s} [{','.join(d['features']) or '-':18s}] {d['status']:8s} {where}")
        show(api(center, "GET", "/api/tour/receivers/reservations?booking_id=book_rx_a"))
        print("\n" + "=" * 84)
        print("  跨服务台助听接收机借还示例全部断言通过 ✓")
        print("  复跑: ./examples/demo_receivers.sh   （每次清空 examples/.receiver_demo/）")
        print("=" * 84)
        return 0
    except DemoFailure as exc:
        print(f"\n[DEMO FAILED] {exc}", file=sys.stderr)
        if CENTER_LOG.exists():
            print("---- center.log 尾部 ----", file=sys.stderr)
            print("\n".join(CENTER_LOG.read_text(errors="replace").splitlines()[-40:]), file=sys.stderr)
        return 1
    finally:
        center.stop()


if __name__ == "__main__":
    raise SystemExit(main())
