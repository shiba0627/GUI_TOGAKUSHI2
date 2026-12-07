
import os
import tkinter as tk
from PIL import Image, ImageTk, ImageGrab, ImageDraw, ImageFont
import time
import threading
import socket
import json
import cv2
import numpy as np
from datetime import datetime

from door_auto_client import DoorAutoClient, STOP_STATES   # [自動通過]

# ==== 定数設定 ====
BUTTON_SIZE = 250
HOVER_TIME  = 0.3
ARC_RADIUS  = 30

#SERVER_HOST = '192.168.1.102'#有線
#SERVER_HOST = '192.168.5.3'#無線(TOGAKUSHI2)
SERVER_HOST = '192.168.143.155'

# ポートを制御用と画像用に分離
CONTROL_PORT = 12345 # 制御・状態
IMAGE_PORT   = 12346 # 画像

# ==== [自動通過] 出入口までの自動走行 ====
DOOR_PORT        = 12347   # door_gui_bridge_node の待ち受けポート
DOOR_BUTTON_SIZE = 220     # 検出・候補ボタンの大きさ [px] (GOは BUTTON_SIZE)
DOOR_MARGIN      = 20      # 周囲のボタンとの余白 [px]
# 実機の速度。'w' / 'a','d' を送ったときの実測値を入れる (プランナーの forward_speed / angular_speed と同じなら経路どおりの時間)
AUTO_FORWARD_SPEED = 0.219   # [m/s]
AUTO_TURN_SPEED    = 0.267   # [rad/s]
AUTO_SEGMENT_GAP   = 0.0     # 前進<->旋回の切り替え時に入れる停止時間 [s]
AUTO_PLAN_MAX_AGE  = 30.0    # 経路を作ってから GO できる時間 [s] (介助者操作などで自機が動く可能性があるため)
AUTO_LOCK_MANUAL   = True    # 自動走行中は STOP 以外の操作ボタンをロックする

# ==== 画像パス ====
IMG_DIR = './img'
FORWARD, BACK, CW, CCW, STOP = [os.path.join(IMG_DIR, name) for name in
    ['forward.png', 'back.png', 'cw.png', 'ccw.png', 'stop.png']]
FORWARD_ACTIVE, BACK_ACTIVE, CW_ACTIVE, CCW_ACTIVE, STOP_ACTIVE = [p.replace('.png', '_active.png') for p in [FORWARD, BACK, CW, CCW, STOP]]
FORWARD_ATTENTION, BACK_ATTENTION, CW_ATTENTION, CCW_ATTENTION, STOP_ATTENTION = [p.replace('.png', '_attention.png') for p in [FORWARD, BACK, CW, CCW, STOP]]
FORWARD_LOCK, BACK_LOCK, CW_LOCK, CCW_LOCK, STOP_LOCK = [p.replace('.png', '_lock.png') for p in [FORWARD, BACK, CW, CCW, STOP]]

# [自動通過] 仮のファイル名。同じく _active / _attention / _lock の4枚1組。無ければ仮画像を自動で描く
DOOR_DETECT, DOOR_CAND1, DOOR_CAND2, DOOR_CAND3, DOOR_GO = [os.path.join(IMG_DIR, name) for name in
    ['door_detect.png', 'door_cand1.png', 'door_cand2.png', 'door_cand3.png', 'door_go.png']]


def button_paths(base):
    return base, base.replace('.png', '_active.png'), base.replace('.png', '_lock.png'), base.replace('.png', '_attention.png')


# [自動通過] 画像が無いときの仮画像 (ボタン画像が揃うまでの仮組用)
_FALLBACK_COLORS = {'normal': (70, 70, 70), 'active': (40, 120, 40), 'attention': (160, 120, 30), 'lock': (30, 30, 30)}
_FALLBACK_TEXT   = {'detect': 'DOOR', 'go': 'GO'}

def load_button_image(path, width, height, kind, label):
    if os.path.exists(path):
        return Image.open(path).resize((width, height))
    img = Image.new('RGB', (width, height), _FALLBACK_COLORS[kind])
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, width - 1, height - 1], outline=(200, 200, 200), width=3)
    text = _FALLBACK_TEXT.get(label, label or '?')
    try:
        font = ImageFont.truetype('arial.ttf', height // 3)
    except OSError:
        font = ImageFont.load_default()
    l, t, r, b = d.textbbox((0, 0), text, font=font)
    d.text(((width - (r - l)) / 2 - l, (height - (b - t)) / 2 - t), text,
           fill=(120, 120, 120) if kind == 'lock' else (240, 240, 240), font=font)
    return img

# ==== ボタンクラス ====
class makeButton:
    def __init__(self, canvas, img_path, dark_path, lock_path, attention_path, area, cmd, oneshot=False, label=None):
        self.canvas = canvas
        width = int(area[2] - area[0])
        height = int(area[3] - area[1])
        self.img         = ImageTk.PhotoImage(load_button_image(img_path, width, height, 'normal', label))
        self.img_dark    = ImageTk.PhotoImage(load_button_image(dark_path, width, height, 'active', label))
        self.img_lock    = ImageTk.PhotoImage(load_button_image(lock_path, width, height, 'lock', label))
        self.img_attention = ImageTk.PhotoImage(load_button_image(attention_path, width, height, 'attention', label))
        self.area = area
        self.stay_time  = HOVER_TIME#滞留時間
        self.enter_time = None
        self.clicked    = False
        self.locked     = False # ロック状態を管理するフラグ
        self.oneshot    = oneshot # [自動通過] Trueなら視線が外れたら押せる状態に戻る (検出ボタン用)
        self.rearm_on_leave = label is not None # [自動通過] 自動通過ボタンのみ: 確定後は一度視線を外すまで再確定しない
        self.need_leave = False
        self.arc_id     = None
        self.arc_radius = ARC_RADIUS
        self.cmd        = cmd
        self.image_id = self.canvas.create_image(area[0], area[1], image=self.img, anchor="nw")

    def lock(self):
        """ボタンをロック状態にする"""
        if not self.locked:
            self.locked = True
            self.reset() # 滞留中などの状態をクリア
            self.canvas.itemconfig(self.image_id, image=self.img_lock)

    def unlock(self):
        """ボタンのロックを解除する"""
        if self.locked:
            self.locked = False
            self.reset()

    def reset(self):
        self.enter_time = None
        self.clicked    = False
        # ロック中でなければ通常の画像に戻す
        if not self.locked:
            self.canvas.itemconfig(self.image_id, image=self.img)
        if self.arc_id:
            self.canvas.delete(self.arc_id)
            self.arc_id = None

    def set_dark_state(self):
        self.enter_time = None
        self.clicked = True
        if self.arc_id:
            self.canvas.delete(self.arc_id)
            self.arc_id = None
        self.canvas.itemconfig(self.image_id, image=self.img_dark)

    def draw_arc(self, x, y, percent):
        if self.arc_id:
            self.canvas.delete(self.arc_id)
        angle = percent * 3.6
        self.arc_id = self.canvas.create_arc(
            x - self.arc_radius, y - self.arc_radius,
            x + self.arc_radius, y + self.arc_radius,
            start=90, extent=-angle, style='pieslice',
            outline='white', fill='black'
        )

    def update(self, cursor_x, cursor_y):
        x1, y1, x2, y2 = self.area
        inside = x1 <= cursor_x <= x2 and y1 <= cursor_y <= y2
        # [自動通過] 一度確定したら、視線が外れるまで再確定しない (同じ要求の繰り返し防止)
        if self.rearm_on_leave and self.need_leave:
            if inside:
                return None
            self.need_leave = False
        # ロック中、またはクリック済みなら何もしない
        if self.locked:
            return None
        if self.clicked:
            if self.oneshot and not inside:   # [自動通過] 視線が外れたら再び押せる
                self.reset()
            return None

        if inside:
            if self.enter_time is None:
                self.enter_time = time.time()
            elapsed = time.time() - self.enter_time
            percent = min(elapsed / self.stay_time * 100, 100)
            self.draw_arc(cursor_x + 40, cursor_y, percent)
            self.canvas.itemconfig(self.image_id, image=self.img_attention)
            if elapsed >= self.stay_time:
                self.set_dark_state()
                self.need_leave = True
                return self.cmd
        else:
            self.reset()
        return None

# ==== GUIアプリ ====
class GUIApp:
    def __init__(self):
        self.root = tk.Tk()
        try:
            self.root.state("zoomed")
        except tk.TclError:                       # Linux では zoomed が使えない
            self.root.attributes("-zoomed", True)
        self.root.update_idletasks()
        self.width  = self.root.winfo_width()
        self.height = self.root.winfo_height()
        self.log=[]
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)#終了を検出
        self.canvas = tk.Canvas(self.root, width=self.width, height=self.height)
        self.canvas.pack(fill="both", expand=True)

        # 背景画像表示用のキャンバスアイテム
        self.tk_image = None # ガベージコレクション防止用
        self.latest_cv_frame = None # OpenCVでデコードした最新の画像
        self.image_on_canvas = self.canvas.create_image(
            self.width / 2, self.height / 2, anchor='center'
        )

        button_list = [
            (FORWARD, FORWARD_ACTIVE, FORWARD_LOCK, FORWARD_ATTENTION, 2/4, 1/6, 'w'),
            (CCW, CCW_ACTIVE, CCW_LOCK, CCW_ATTENTION, 1/4, 3/6, 'a'),
            (CW, CW_ACTIVE, CW_LOCK, CW_ATTENTION, 3/4, 3/6, 'd'),
            (STOP, STOP_ACTIVE, STOP_LOCK, STOP_ATTENTION, 2/4, 3/6, 's'),
            (BACK, BACK_ACTIVE, BACK_LOCK, BACK_ATTENTION, 2/4, 5/6, 'z'),
        ]

        # ボタンをコマンド名で管理
        self.button_map = {}
        for img, dark, lock, attention, cx, cy, cmd in button_list:
            area = self.calc_area(cx * self.width, cy * self.height)
            button = makeButton(self.canvas, img, dark, lock, attention, area, cmd)
            self.button_map[cmd] = button

        # 初期状態をSTOPに設定
        self.last_activated_button = self.button_map['s']
        self.last_activated_button.set_dark_state()
        self.last_sent_data = 's'

        # 制御用UDPソケット
        self.control_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.control_sock.settimeout(0.1)

        self.mode = 'USER'
        self.robot_state = None      # [自動通過] 受信した robot_state そのもの (STOP/USER/HELPER/GAME/ERROR)
        self.obstacle_locks = []     # [自動通過] 障害物による手動ボタンのロック

        self.setup_door_ui()         # [自動通過]

        # 制御データ受信用スレッド起動
        threading.Thread(target=self.receive_control_data, daemon=True).start()

        # 画像受信用スレッド起動
        threading.Thread(target=self.receive_image_data, daemon=True).start()

        self.check_cursor()

    def calc_area(self, cx, cy, size=BUTTON_SIZE):
        half = size / 2
        return (cx - half, cy - half, cx + half, cy + half)
    def logger(self, cmd):
        if cmd is None:
            return
        now = datetime.now()
        self.log.append(str(now)+' ' +cmd)

    # ==== [自動通過] 画面配置 ====
    def setup_door_ui(self):
        """十字のボタン配置の四隅に置く。
           左上: 俯瞰図とメッセージ / 右上: 検出ボタン / 左下: 候補ボタン 1-3 / 右下: GO"""
        W, H, half, m = self.width, self.height, BUTTON_SIZE / 2, DOOR_MARGIN
        left_x1  = W * 2/4 - half - m          # 前進/後退ボタンの左端より左
        right_x0 = W * 2/4 + half + m
        top_y1   = H * 3/6 - half - m          # 左右旋回ボタンの上端より上
        bot_y0   = H * 3/6 + half + m

        # 左上: 俯瞰図 (正方形) + メッセージ
        self.map_size = int(max(80, min(top_y1 - m, (left_x1 - m) * 0.55)))
        self.map_tk = None
        self.map_version = -1
        self.map_item = self.canvas.create_image(m, m, anchor='nw')
        tx0 = m + self.map_size + 10
        self.status_bg = self.canvas.create_rectangle(tx0 - 6, m - 4, left_x1, m + 150,
                                                      fill='black', outline='')
        self.status_item = self.canvas.create_text(tx0, m, anchor='nw', fill='white',
                                                   width=max(50, left_x1 - tx0 - 6),
                                                   font=('Meiryo', 16, 'bold'), text='')

        s = min(DOOR_BUTTON_SIZE, top_y1 - m, W - right_x0 - m)
        self.door_buttons = {}
        self.door_buttons['door_detect'] = makeButton(
            self.canvas, *button_paths(DOOR_DETECT),
            self.calc_area((right_x0 + W) / 2, top_y1 / 2, s), 'door_detect', oneshot=True, label='detect')

        s = min(DOOR_BUTTON_SIZE, (left_x1 - 4 * m) / 3, H - bot_y0 - m)
        cy = (bot_y0 + H) / 2
        for i, path in enumerate([DOOR_CAND1, DOOR_CAND2, DOOR_CAND3], start=1):
            cx = left_x1 / 2 + (i - 2) * (s + m)
            self.door_buttons[f'door_{i}'] = makeButton(
                self.canvas, *button_paths(path), self.calc_area(cx, cy, s), f'door_{i}', label=str(i))

        s = min(BUTTON_SIZE, W - right_x0 - m, H - bot_y0 - m)
        self.door_buttons['door_go'] = makeButton(
            self.canvas, *button_paths(DOOR_GO),
            self.calc_area((right_x0 + W) / 2, cy, s), 'door_go', label='go')

        self.door = DoorAutoClient(SERVER_HOST, DOOR_PORT, AUTO_FORWARD_SPEED, AUTO_TURN_SPEED,
                                   plan_max_age=AUTO_PLAN_MAX_AGE, segment_gap=AUTO_SEGMENT_GAP,
                                   log=self.logger)
        self.refresh_locks()

    # ==== [自動通過] ボタン操作 ====
    def on_door_button(self, cmd, now):
        if cmd == 'door_detect':
            self.door.request_detect(now)
        elif cmd.startswith('door_') and cmd[5:].isdigit():
            rank = int(cmd[5:])
            if not self.door.select(rank, now):
                self.door_buttons[cmd].reset()
        elif cmd == 'door_go':
            if self.door.start_auto(now, self.robot_state):
                # 走行中は STOP を視線で押せるようにしておく
                if self.last_activated_button:
                    self.last_activated_button.reset()
                self.last_activated_button = None
                self.button_map['s'].reset()
                self.last_sent_data = 's'
            else:
                self.door_buttons['door_go'].reset()
        self.refresh_locks()

    def set_stopped(self):
        """STOPを選んだ状態にする (自動走行の終了時)。"""
        stop = self.button_map['s']
        if self.last_activated_button and self.last_activated_button is not stop:
            self.last_activated_button.reset()
        stop.set_dark_state()
        self.last_activated_button = stop
        self.last_sent_data = 's'
        self.door_buttons['door_go'].reset()

    def refresh_locks(self):
        """手動ボタン (障害物/自動走行中) と自動通過ボタン (状態) のロックを反映。"""
        running = self.door.running
        manual_locks = set(self.obstacle_locks)
        if running and AUTO_LOCK_MANUAL:
            manual_locks |= {'w', 'a', 'd', 'z'}
        for cmd, button in self.button_map.items():
            if cmd in manual_locks:
                button.lock()
            else:
                button.unlock()
        # 現在アクティブなボタンがロックされたら、STOP
        if self.last_activated_button and self.last_activated_button.locked:
            self.last_activated_button = self.button_map['s']
            self.last_activated_button.set_dark_state()
            self.last_sent_data = 's'

        now = time.monotonic()
        busy, ranks = self.door.busy, self.door.ranks
        want = {'door_detect': busy, 'door_go': not running and not self.door.can_start(now, self.robot_state)}
        for i in (1, 2, 3):
            want[f'door_{i}'] = busy or i not in ranks
        if running:
            want['door_go'] = False      # 走行中は GO を「押された」表示のまま
        for cmd, locked in want.items():
            button = self.door_buttons[cmd]
            was_locked = button.locked
            if locked:
                button.lock()
            else:
                button.unlock()
                if was_locked and cmd == f'door_{self.door.selected}':
                    button.set_dark_state()   # ロック解除で消えた選択表示を戻す
        # 選択中以外の候補ボタンは押せる表示に戻す
        for i in (1, 2, 3):
            b = self.door_buttons[f'door_{i}']
            if b.clicked and not b.locked and i != self.door.selected:
                b.reset()
        go = self.door_buttons['door_go']
        if running and not go.clicked:
            go.set_dark_state()

    def update_door_display(self, now):
        lines = self.door.status_lines(now, self.robot_state)
        if self.robot_state is None:
            lines.append('(ロボット状態 未受信)')
        self.canvas.itemconfig(self.status_item, text='\n'.join(lines))
        if self.door.map_version != self.map_version and self.door.map_jpeg is not None:
            self.map_version = self.door.map_version
            frame = cv2.imdecode(np.frombuffer(self.door.map_jpeg, np.uint8), cv2.IMREAD_COLOR)
            if frame is not None:
                pil = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)).resize((self.map_size, self.map_size))
                self.map_tk = ImageTk.PhotoImage(pil)
                self.canvas.itemconfig(self.map_item, image=self.map_tk)
        self.canvas.tag_raise(self.map_item)
        self.canvas.tag_raise(self.status_bg)
        self.canvas.tag_raise(self.status_item)

    def update_lock_status(self, locked_cmds):
        """ボタンのロック状態をGUIに反映"""
        self.obstacle_locks = list(locked_cmds)   # [自動通過] 自動通過側のロックとまとめて反映
        self.refresh_locks()


    def send_command(self, cmd, force=False):
        """Joy相当のデータをUDP送信 (force=True: 自動走行。STOP以外のモードで送る)"""
        if cmd == 'w':   msg = "0.0, 0.11"
        elif cmd == 'z': msg = "0.0, -0.15"
        elif cmd == 'a': msg = "0.18, 0.0"
        elif cmd == 'd': msg = "-0.18, 0.0"
        else:            msg = "0.0, 0.0"

        try:
            if force and self.robot_state not in STOP_STATES:
                self.control_sock.sendto(msg.encode('utf-8'), (SERVER_HOST, CONTROL_PORT))
            elif self.mode == 'USER':
                # 制御ポートに送信
                self.control_sock.sendto(msg.encode('utf-8'), (SERVER_HOST, CONTROL_PORT))
            elif self.mode == 'GAME':
                #  制御ポートに送信
                self.control_sock.sendto(msg.encode('utf-8'), (SERVER_HOST, CONTROL_PORT))
            else:
                zero = "0.0, 0.0"
                #  制御ポートに送信
                self.control_sock.sendto(zero.encode('utf-8'), (SERVER_HOST, CONTROL_PORT))
        except Exception as e:
            print(f"[送信エラー] {e}")

    def receive_control_data(self):
        """サーバーからの制御データ(状態・障害物)受信 (旧 receive_data)"""
        while True:
            try:
                # 制御ソケットから受信
                data, _ = self.control_sock.recvfrom(1024)
                # 受信データがシングルクォートの場合があるので、JSON用にダブルクォートに置換
                msg_str = data.decode('utf-8').replace("'", '"')

                try:
                    # obstacle_data に {'obstacle_front': 0, ...} のようなデータが入る
                    obstacle_data = json.loads(msg_str)
                    print(obstacle_data)
                    # 障害物データからロックするコマンドのリストを動的に作成
                    commands_to_lock = []
                    if obstacle_data.get('obstacle_front') == 1:
                        commands_to_lock.append('w') # 前進ボタン
                    if obstacle_data.get('obstacle_back') == 1:
                        commands_to_lock.append('z') # 後退ボタン
                    if obstacle_data.get('obstacle_left') == 1:
                        commands_to_lock.append('a') # 左回転(CCW)ボタン
                    if obstacle_data.get('obstacle_right') == 1:
                        commands_to_lock.append('d') # 右回転(CW)ボタン
                    mode = obstacle_data.get('robot_state')
                    self.robot_state = mode   # [自動通過]
                    if mode == 'USER':
                        self.mode = 'USER'
                    elif mode == 'GAME':
                        self.mode = 'GAME'
                    else:
                        self.mode = 'HELPER'

                    # 構築したコマンドリストを使ってGUIの更新を依頼
                    self.root.after(0, self.update_lock_status, commands_to_lock)

                except (json.JSONDecodeError, TypeError, AttributeError):
                    # JSONとして解釈できない場合は、そのままログに表示
                    print(f"[UDP応答] {data.decode('utf-8')}")

            except socket.timeout:
                continue
            except Exception as e:
                print(f"[制御受信エラー] {e}")

    def receive_image_data(self):
        """サーバーからの画像データ受信"""

        image_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # 画像ポートで待ち受け
        image_sock.bind(('0.0.0.0', IMAGE_PORT))
        image_sock.settimeout(1.0) # 1秒タイムアウト

        while True:
            try:
                # 65536 バイトのバッファでデータを受信
                data, _ = image_sock.recvfrom(65536)

                # 受信したバイトデータをnumpy配列に変換
                np_arr = np.frombuffer(data, dtype=np.uint8)

                # numpy配列をOpenCVの画像形式(BGR)にデコード
                frame = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)

                if frame is not None:
                    # デコード成功したら最新のフレームとして保持
                    self.latest_cv_frame = frame

            except socket.timeout:
                # タイムアウトは正常（画像が来ていないだけ）
                continue
            except Exception as e:
                print(f"[画像受信エラー] {e}")


    def update_image_display(self):
        """キャンバスの背景画像を更新する"""
        if self.latest_cv_frame is None:
            return

        try:
            # OpenCV(BGR) -> PIL(RGB)
            cv_rgb = cv2.cvtColor(self.latest_cv_frame, cv2.COLOR_BGR2RGB)
            pil_img = Image.fromarray(cv_rgb)

            # キャンバスサイズに合うようにリサイズ (アスペクト比維持)
            img_w, img_h = pil_img.size
            ratio = min(self.width / img_w, self.height / img_h)
            new_w = int(img_w * ratio)
            new_h = int(img_h * ratio)

            pil_img_resized = pil_img.resize((new_w, new_h), Image.Resampling.LANCZOS)

            # PIL -> PhotoImage
            # ★ self.tk_image に保持しないとガベージコレクションで消える
            self.tk_image = ImageTk.PhotoImage(image=pil_img_resized)

            # キャンバスの画像を更新
            self.canvas.itemconfig(self.image_on_canvas, image=self.tk_image)
            # 画像をボタンの背面に移動
            self.canvas.lower(self.image_on_canvas)

        except Exception as e:
            print(f"[画像表示エラー] {e}")


    def check_cursor(self):
        """マウス位置の定期監視"""
        x = self.root.winfo_pointerx() - self.root.winfo_rootx()
        y = self.root.winfo_pointery() - self.root.winfo_rooty()
        now = time.monotonic()

        # [自動通過] 受信処理・自動走行の終了
        for name, reason in self.door.poll(now):
            if name == 'auto_end':
                self.set_stopped()
        if self.door.running and self.robot_state in STOP_STATES:
            self.door.stop_auto(f'{self.robot_state}モード')
            self.set_stopped()

        activated_button_this_frame = None
        for button in self.button_map.values():
            cmd = button.update(x, y)
            if cmd:
                # [自動通過] 走行中に STOP (や手動操作) が押されたら自動走行をやめる
                if self.door.running:
                    self.door.stop_auto('STOP' if cmd == 's' else '手動操作')
                elif cmd != 's':
                    self.door.invalidate('手動操作')   # 自機が動くので候補・経路は使えない
                activated_button_this_frame = button
                self.last_sent_data = cmd
                self.logger(cmd)

        if activated_button_this_frame and self.last_activated_button != activated_button_this_frame:
            if self.last_activated_button:
                self.last_activated_button.reset()
            self.last_activated_button = activated_button_this_frame
        if activated_button_this_frame:
            self.door_buttons['door_go'].reset()

        # [自動通過] 自動通過ボタン
        for button in self.door_buttons.values():
            cmd = button.update(x, y)
            if cmd:
                self.logger(cmd)
                self.on_door_button(cmd, now)
        self.refresh_locks()

        # 常に self.last_sent_data に基づいてコマンドを送信
        #threading.Thread(target=self.send_command, args=(self.last_sent_data,), daemon=True).start()
        auto_cmd = self.door.current_command(now)   # [自動通過] 走行中は経路の指令
        if auto_cmd is not None:
            self.send_command(auto_cmd, force=True)
        else:
            self.send_command(self.last_sent_data)
        # 画像表示を更新
        self.update_image_display()
        self.update_door_display(now)   # [自動通過]

        #self.root.after(33, self.check_cursor) # 約30fps
        self.root.after(50, self.check_cursor)
    def on_close(self):
        self.door.close()   # [自動通過]
        self.save_log()
        self.root.destroy()
    def save_log(self):
        if not self.log:
            return

        log_dir = "output"
        os.makedirs(log_dir, exist_ok=True)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filepath = os.path.join(log_dir, f"mainLOG_{timestamp}.txt")

        with open(filepath, "w", encoding="utf-8") as f:
            for line in self.log:
                f.write(line + "\n")

    def run(self):
        self.root.mainloop()

# ==== メイン ====
if __name__ == '__main__':
    GUIApp().run()
