"""出入口までの自動走行: GUI(視線入力PC)側のクライアント (Tk/ROS 非依存)。

main.py から使う。車いす側の door_gui_bridge_node.py と UDP(JSON) でやり取りし、
受け取った経路 (前進 / その場左旋回 / その場右旋回 の列) を、手動操作と同じボタン指令
('w' / 'a' / 'd') として時間どおりに出す。

状態:
  IDLE -> (検出) DETECTING -> CANDIDATES -> (候補を選ぶ) PLANNING -> READY -> (GO) RUNNING -> IDLE
  RUNNING は経路の終わり・STOP・STOPモードで IDLE に戻る。走行後は候補・経路を消す (自機が動いたため)。

各動作の終わりの判定 (use_odom):
  True  : オドメトリ。走行開始時の姿勢を基準に、各動作の終わりの目標姿勢を絶対値で決めておき、
          前進は「目標地点を通る、進行方向に垂直な線」を越えたら、旋回は目標の向きに達したら次へ進む。
          前の動作の行き過ぎ・不足は次の目標で吸収されるので、切り替えのたびに誤差がたまらない。
          停止指令の後の惰性 (むだ時間+減速) の分は、オドメトリから推定した今の速度 × stop_time だけ
          早めに止めて打ち消す。(前進中は向きを直せないので、横方向のずれだけは残る)
  False : 時間。各動作を 移動量 / 実機速度 [s] だけ送る (従来)。
"""

import json
import math
import queue
import socket
import threading

IDLE, DETECTING, CANDIDATES, PLANNING, READY, RUNNING = (
    "IDLE", "DETECTING", "CANDIDATES", "PLANNING", "READY", "RUNNING")
BUSY_STATES = (DETECTING, PLANNING, RUNNING)
STOP_STATES = ("STOP", "ERROR")   # このロボット状態では自動走行しない
CMD_NAMES = {"w": "前進", "a": "左旋回", "d": "右旋回", "s": "停止"}


def build_schedule(steps, dt, forward_speed, turn_speed, segment_gap=0.0):
    """steps [[cmd, n, amount]] -> [(t_start, t_end, cmd)]。
    実機の速度 (forward_speed [m/s], turn_speed [rad/s]) で必要量だけ動く時間を割り当てる。
    速度が0以下なら プランナーと同じ n*dt を使う。動作の切り替え間に segment_gap [s] 停止を入れる。"""
    out, t = [], 0.0
    for cmd, n, amount in steps:
        speed = forward_speed if cmd == "w" else turn_speed
        dur = amount / speed if speed > 0 and amount > 0 else n * dt
        out.append((t, t + dur, cmd))
        t += dur + segment_gap
    return out


def plan_targets(steps):
    """steps -> 各動作の終わりの姿勢 [(cmd, x, y, yaw)] (走行開始時の自機を原点とする座標)。"""
    x = y = th = 0.0
    out = []
    for cmd, n, amount in steps:
        if cmd == "w":
            x += amount * math.cos(th)
            y += amount * math.sin(th)
        elif cmd == "a":
            th += amount
        elif cmd == "d":
            th -= amount
        out.append((cmd, x, y, th))
    return out


def _wrap(a):
    return math.atan2(math.sin(a), math.cos(a))


class DoorAutoClient:
    def __init__(self, host, port, forward_speed=0.219, turn_speed=0.267, detect_timeout=6.0,
                 plan_timeout=35.0, plan_max_age=30.0, segment_gap=0.0, log=None,
                 use_odom=True, stop_time=0.0, lead_dist=0.0, lead_yaw=0.0, odom_timeout=0.5, odom_wait=1.5,
                 segment_timeout_factor=2.0, segment_timeout_extra=2.0):
        self.addr = (host, int(port))
        self.forward_speed, self.turn_speed = float(forward_speed), float(turn_speed)
        self.detect_timeout, self.plan_timeout = float(detect_timeout), float(plan_timeout)
        self.plan_max_age, self.segment_gap = float(plan_max_age), float(segment_gap)
        self._log = log or (lambda s: None)
        self.use_odom = bool(use_odom)
        self.stop_time = float(stop_time)   # 停止指令から止まるまでの時間 [s]: 今の速度×これ だけ早めに止める
        self.lead_dist, self.lead_yaw = float(lead_dist), float(lead_yaw)   # さらに固定で早めに止める量 [m] / [rad]
        self._vel = (0.0, 0.0)              # オドメトリから推定した (並進 [m/s], 角速度 [rad/s])
        self.odom_timeout, self.odom_wait = float(odom_timeout), float(odom_wait)
        self.seg_timeout_factor, self.seg_timeout_extra = float(segment_timeout_factor), float(segment_timeout_extra)

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("0.0.0.0", 0))       # 返信は送信元ポートに返ってくる
        self.sock.settimeout(0.5)
        self._q = queue.Queue()
        self._alive = True
        threading.Thread(target=self._recv_loop, daemon=True).start()

        self.state = IDLE
        self.cands, self.detect_id, self.selected, self.plan = [], None, None, None
        self.message = "出入口ボタンで候補を検出"
        self.map_jpeg, self.map_version = None, 0
        self._seq, self._wait_seq, self._t_req = 0, None, 0.0
        self._schedule, self._t0, self._cmd_now = None, 0.0, None
        self._events = []
        self._odom = None            # (x, y, 連続yaw, 受信時刻now) ※ poll で更新
        self._odom_raw_yaw = None
        self._anchor = None          # 走行開始時のオドメトリ姿勢
        self._targets, self._seg, self._seg_t0, self._gap_until = None, 0, 0.0, 0.0
        self.last_result = None      # 直近の走行結果 (終点誤差など)

    # ---- 通信 ----
    def _recv_loop(self):
        while self._alive:
            try:
                data, _ = self.sock.recvfrom(65536)
            except socket.timeout:
                continue
            except OSError:
                break
            self._q.put(data)

    def _send(self, obj):
        self._seq += 1
        obj["seq"] = self._seq
        try:
            self.sock.sendto(json.dumps(obj, ensure_ascii=False).encode("utf-8"), self.addr)
        except OSError as e:
            self._log(f"door: 送信エラー {e!r}")
        return self._seq

    def close(self):
        self._alive = False
        try:
            self.sock.close()
        except OSError:
            pass

    # ---- 問い合わせ ----
    @property
    def busy(self):
        return self.state in BUSY_STATES

    @property
    def running(self):
        return self.state == RUNNING

    @property
    def ranks(self):
        return [c["rank"] for c in self.cands]

    def can_start(self, now, robot_state=None):
        return (self.state == READY and self.plan is not None and bool(self.plan["steps"])
                and robot_state not in STOP_STATES and now - self.plan["t"] <= self.plan_max_age)

    def remaining(self, now):
        if not self.running:
            return 0.0
        if self.use_odom:   # 残りの動作の予定時間の合計 (目安)
            return sum(b - a for a, b, _ in self._schedule[self._seg:])
        return max(0.0, self._schedule[-1][1] - (now - self._t0))

    def status_lines(self, now, robot_state=None):
        lines = [self.message]
        if self.state == READY and self.plan is not None:
            if robot_state in STOP_STATES:
                lines.append(f"{robot_state}モードのため開始できません")
            else:
                lines.append(f"GO で出発 (有効 残り {max(0.0, self.plan_max_age - (now - self.plan['t'])):.0f} s)")
        elif self.running:
            lines.append(f"{CMD_NAMES.get(self._cmd_now, '')}中  残り {self.remaining(now):.1f} s")
            lines.append("STOP で中断")
        return lines

    # ---- 操作 ----
    def request_detect(self, now):
        if self.busy:
            return False
        self._clear()
        self.state, self.message = DETECTING, "出入口を検出中..."
        self._wait_seq, self._t_req = self._send({"type": "detect"}), now
        self._log("door: detect request")
        return True

    def select(self, rank, now):
        if self.state not in (CANDIDATES, READY) or rank not in self.ranks:
            return False
        self.selected, self.plan = rank, None
        self.state, self.message = PLANNING, f"候補 {rank} への経路を計算中..."
        self._wait_seq = self._send({"type": "plan", "detect_id": self.detect_id, "rank": rank})
        self._t_req = now
        self._log(f"door: plan request rank={rank}")
        return True

    def start_auto(self, now, robot_state=None):
        if not self.can_start(now, robot_state):
            return False
        self._schedule = build_schedule(self.plan["steps"], self.plan["dt"], self.forward_speed,
                                        self.turn_speed, self.segment_gap)
        self._t0, self.state = now, RUNNING
        self._anchor, self._targets, self._seg, self._settle_t0 = None, None, 0, None
        self._odom = self._odom_raw_yaw = None      # 走行開始後に届いたものだけ使う
        self._vel = (0.0, 0.0)
        self.message = f"候補 {self.selected} へ自動走行中"
        self._send({"type": "event", "event": "auto_start", "rank": self.selected,
                    "steps": self.plan["steps"], "use_odom": self.use_odom, "schedule": [[round(a, 2), round(b, 2), c]
                                                               for a, b, c in self._schedule]})
        self._log(f"door: auto_start rank={self.selected} steps={self.plan['steps']} "
                  f"duration={self._schedule[-1][1]:.1f}s")
        return True

    def current_command(self, now):
        """走行中なら今送るべき指令 ('w'/'a'/'d'/'s')。走行中でなければ None。
        経路の終わりに達したらここで終了する (その周期は 's' を返す)。"""
        if not self.running:
            return None
        cmd = self._odom_command(now) if self.use_odom else self._time_command(now)
        self._cmd_now = cmd
        return cmd

    def _time_command(self, now):
        e = now - self._t0
        for t_start, t_end, cmd in self._schedule:
            if e < t_start:
                return "s"          # 動作の切り替え間の停止
            if e < t_end:
                return cmd
        self._finish("done", "経路の終点に到着しました")
        return "s"

    def _odom_command(self, now):
        od = self._odom
        if od is None or now - od[3] > self.odom_timeout:
            if self._anchor is None and now - self._t0 < self.odom_wait:
                return "s"          # 最初のオドメトリ待ち
            self._finish("odom_lost", "オドメトリが届かないため停止しました")
            return "s"
        px, py, pyaw, _ = od
        if self._anchor is None:    # 走行開始時の姿勢を基準に、各動作の目標姿勢を決める
            self._anchor = (px, py, pyaw)
            c, s_ = math.cos(pyaw), math.sin(pyaw)
            self._targets = [(cmd, px + c * x - s_ * y, py + s_ * x + c * y, pyaw + th)
                             for cmd, x, y, th in plan_targets(self.plan["steps"])]
            self._seg, self._seg_t0, self._gap_until = 0, now, now
        while self._seg < len(self._targets):
            if now < self._gap_until:
                return "s"
            cmd, tx, ty, tyaw = self._targets[self._seg]
            if self._reached(cmd, tx, ty, tyaw, px, py, pyaw):
                self._seg += 1
                if self._seg < len(self._targets) and self.segment_gap > 0:
                    self._gap_until = now + self.segment_gap
                self._seg_t0 = max(now, self._gap_until)
                continue
            plan_dur = self._schedule[self._seg][1] - self._schedule[self._seg][0]
            if now - self._seg_t0 > plan_dur * self.seg_timeout_factor + self.seg_timeout_extra:
                self._finish("timeout", f"{CMD_NAMES[cmd]}が予定時間内に終わらないため停止しました")
                return "s"
            return cmd
        # 全動作の終了: 停止指令を出したまま、止まるのを待ってから誤差を確定する
        if self._settle_t0 is None:
            self._settle_t0 = now
        v, w = self._vel
        if (abs(v) > 0.01 or abs(w) > 0.02) and now - self._settle_t0 < 2.0:
            return "s"
        _, tx, ty, tyaw = self._targets[-1]
        pe, ae = math.hypot(px - tx, py - ty), pyaw - tyaw
        self.last_result = dict(pos_err=pe, yaw_err=ae)
        self._finish("done", f"経路の終点に到着しました (誤差 {pe * 100:.0f} cm / {math.degrees(ae):+.0f} deg)",
                     pos_err=round(pe, 3), yaw_err_deg=round(math.degrees(ae), 1))
        return "s"

    def _reached(self, cmd, tx, ty, tyaw, px, py, pyaw):
        v, w = self._vel
        if cmd == "w":   # 目標地点を通り進行方向に垂直な線を (惰性で) 越えるか
            lead = self.lead_dist + max(0.0, v) * self.stop_time
            return (px - tx) * math.cos(tyaw) + (py - ty) * math.sin(tyaw) >= -lead
        lead = self.lead_yaw + abs(w) * self.stop_time
        if cmd == "a":
            return pyaw >= tyaw - lead
        return pyaw <= tyaw + lead

    def stop_auto(self, reason):
        if self.running:
            self._finish(reason, f"自動走行を中断しました ({reason})")
            return True
        return False

    def invalidate(self, reason):
        """自機が動いたので候補・経路を捨てる (手動操作時に呼ぶ)。"""
        if self.state in (CANDIDATES, PLANNING, READY):
            self._clear()
            self.state, self.message = IDLE, f"{reason}のため候補を消しました"
            self._log(f"door: invalidate ({reason})")

    def poll(self, now):
        """受信処理とタイムアウト判定。発生したイベントのリスト [(name, detail)] を返す。"""
        while True:
            try:
                data = self._q.get_nowait()
            except queue.Empty:
                break
            if data[:2] == b"\xff\xd8":
                self.map_jpeg, self.map_version = data, self.map_version + 1
                continue
            try:
                r = json.loads(data.decode("utf-8"))
                if r.get("type") == "odom":
                    self._on_odom(r, now)
                    continue
                self._on_reply(r, now)
            except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError) as e:
                self._log(f"door: 不正な応答 {e!r}")

        if self.state == DETECTING and now - self._t_req > self.detect_timeout:
            self._clear()
            self.state, self.message = IDLE, "検出の応答がありません (door_gui_bridge_node を確認)"
        elif self.state == PLANNING and now - self._t_req > self.plan_timeout:
            self.state, self.message, self._wait_seq = CANDIDATES, "経路計算の応答がありません", None
            self.selected = None
        elif self.state == READY and now - self.plan["t"] > self.plan_max_age:
            self._clear()
            self.state, self.message = IDLE, "時間が経ったので、もう一度検出してください"
        ev, self._events = self._events, []
        return ev

    # ---- 内部 ----
    def _on_odom(self, r, now):
        x, y, raw = float(r["x"]), float(r["y"]), float(r["yaw"])
        t = now - float(r.get("age", 0.0))          # 鮮度の判定用 (こちらの時計)
        ts = float(r.get("t", t))                   # 速度推定用 (オドメトリの計測時刻。通信の揺れを含まない)
        if self._odom is None:
            yaw = raw
        else:      # 連続な角度にする (±180 deg をまたいでも比較できるように)
            yaw = self._odom[2] + _wrap(raw - self._odom_raw_yaw)
            dt = ts - self._odom_ts
            if dt > 1e-3:          # 同じオドメトリの再送は速度推定に使わない
                px, py, pyaw, _ = self._odom
                d = (x - px) * math.cos(pyaw) + (y - py) * math.sin(pyaw)   # 前向き成分
                a = 0.5   # 平滑化
                self._vel = (a * d / dt + (1 - a) * self._vel[0], a * (yaw - pyaw) / dt + (1 - a) * self._vel[1])
        if self._odom is None or ts - self._odom_ts > 1e-3:
            self._odom_ts = ts
        self._odom, self._odom_raw_yaw = (x, y, yaw, t), raw

    def _on_reply(self, r, now):
        if r.get("seq") != self._wait_seq:
            return                         # 古い/関係ない応答
        self._wait_seq = None
        if r["type"] == "detect" and self.state == DETECTING:
            if r.get("ok"):
                self.cands, self.detect_id = r["candidates"], r["detect_id"]
                self.state = CANDIDATES
                self.message = f"出入口候補 {len(self.cands)} 件: 番号を選んでください"
            else:
                self.state, self.message = IDLE, f"検出失敗: {r.get('error', '')}"
            self._log(f"door: detect reply ok={r.get('ok')} n={len(r.get('candidates', []))}")
        elif r["type"] == "plan" and self.state == PLANNING:
            if r.get("ok"):
                self.plan = dict(steps=r["steps"], dt=r["dt"], reached=r["reached"], t=now)
                dur = build_schedule(r["steps"], r["dt"], self.forward_speed, self.turn_speed,
                                     self.segment_gap)[-1][1]
                self.state = READY
                self.message = f"候補 {self.selected}: 経路あり (約 {dur:.0f} s)"
            else:
                self.state, self.selected = CANDIDATES, None
                self.message = f"経路なし: {r.get('error', '')}  別の候補を選ぶか再検出"
            self._log(f"door: plan reply ok={r.get('ok')} steps={r.get('steps')}")

    def _finish(self, reason, message, **extra):
        self._send({"type": "event", "event": "auto_end", "reason": reason, **extra})
        self._log(f"door: auto_end ({reason}) {message}")
        self._clear()
        self.state, self.message = IDLE, message
        self._events.append(("auto_end", reason))

    def _clear(self):
        self.cands, self.detect_id, self.selected, self.plan = [], None, None, None
        self._schedule, self._wait_seq, self._cmd_now = None, None, None
        self._anchor, self._targets = None, None
