"""視線入力式電動車いす GUI (画面分割版)。

main.py の別バージョン。操作画面と自動走行画面を分ける。
  操作画面 (MANUAL): 前進/旋回/停止/後退の十字ボタン + 左上の [AUTO] ボタン (自動走行画面へ)
  自動走行画面 (AUTO): 左に俯瞰図とメッセージ、右に 検出 / 候補1-3 / GO / STOP / [MANUAL] (操作画面へ)

画面切替の決まり:
  - 自動走行画面に入るときは必ず停止 ('s') にする (手動の前進などを持ち込まない)
  - 自動走行中は [MANUAL] をロック (止めるときは STOP を使う)
  - 切替直後は、視線が一度ボタンから外れるまで新しい画面のボタンを確定しない (誤確定防止)
  - 終点に到着したら操作画面に戻る (AUTO_RETURN_ON_ARRIVAL)

車いす側 (door_gui_bridge_node.py) と door_auto_client.py は main.py と共通。
"""

import os
import tkinter as tk
from PIL import Image, ImageTk, ImageDraw, ImageFont
import time
import threading
import socket
import json
import cv2
import numpy as np
from datetime import datetime
import math

from door_auto_client import DoorAutoClient, STOP_STATES

# ==== 定数設定 ====
BUTTON_SIZE = 250
HOVER_TIME  = 0.5
ARC_RADIUS  = 30

#SERVER_HOST = '192.168.1.102'#有線
SERVER_HOST = '192.168.5.3'#無線(TOGAKUSHI2)
#SERVER_HOST = '192.168.143.155'

CONTROL_PORT = 12345 # 制御・状態
IMAGE_PORT   = 12346 # 画像

# ==== 出入口までの自動走行 ====
DOOR_PORT        = 12347   # door_gui_bridge_node の待ち受けポート
DOOR_BUTTON_SIZE = 220     # 操作画面の [AUTO] ボタンの大きさ [px]
DOOR_MARGIN      = 20      # 余白 [px]
AUTO_FORWARD_SPEED = 0.219   # [m/s]   'w' を送ったときの実測値
AUTO_TURN_SPEED    = 0.267   # [rad/s] 'a','d' を送ったときの実測値
AUTO_SEGMENT_GAP   = 0.0     # 前進<->旋回の切り替え時に入れる停止時間 [s]
AUTO_PLAN_MAX_AGE  = 30.0    # 経路を作ってから GO できる時間 [s]
AUTO_USE_ODOM      = True    # 各動作の終わりをオドメトリで判定する (False: 時間で判定)
AUTO_STOP_TIME     = 0.0     # 惰性の補正 [s] (0 で無効)
AUTO_LEAD_DIST     = 0.0     # さらに固定で、前進を目標より手前で止める量 [m]
AUTO_LEAD_YAW_DEG  = 0.0     # さらに固定で、旋回を目標より手前で止める量 [deg]
# ==== 画面切替 ====
SCREEN_MANUAL, SCREEN_AUTO = 'MANUAL', 'AUTO'
AUTO_DETECT_ON_ENTER  = False  # True: 自動走行画面に入ったら すぐ出入口検出を始める
AUTO_RETURN_ON_ARRIVAL = True  # True: 終点に到着したら操作画面に戻る (STOP で中断したときは戻らない)
STATUS_HEIGHT = 170            # 自動走行画面のメッセージ欄の高さ [px]
NOTICE_TIME   = 5.0            # 操作画面に自動走行のメッセージを出しておく時間 [s]

# ==== 画像パス ====1
IMG_DIR = './img'
FORWARD, BACK, CW, CCW, STOP = [os.path.join(IMG_DIR, name) for name in
    ['forward.png', 'back.png', 'cw.png', 'ccw.png', 'stop.png']]

# 仮のファイル名。_active / _attention / _lock の4枚1組。無ければ仮画像を自動で描く
DOOR_DETECT, DOOR_CAND1, DOOR_CAND2, DOOR_CAND3, DOOR_GO = [os.path.join(IMG_DIR, name) for name in
    ['detect.png', 'candidate1.png', 'candidate2.png', 'candidate3.png', 'go.png']]
MODE_AUTO, MODE_MANUAL = [os.path.join(IMG_DIR, name) for name in ['auto.png', 'manual.png']]


def button_paths(base):
    """(通常, 確定, ロック, 注視) の順"""
    return base, base.replace('.png', '_active.png'), base.replace('.png', '_lock.png'), base.replace('.png', '_attention.png')


# 画像が無いときの仮画像
_FALLBACK_COLORS = {'normal': (70, 70, 70), 'active': (40, 120, 40), 'attention': (160, 120, 30), 'lock': (30, 30, 30)}
_FALLBACK_TEXT   = {'detect': 'DOOR', 'go': 'GO', 'auto': 'AUTO', 'manual': 'MANUAL', 'stop': 'STOP'}

def load_button_image(path, width, height, kind, label):
    if os.path.exists(path):
        return Image.open(path).resize((width, height))
    img = Image.new('RGB', (width, height), _FALLBACK_COLORS[kind])
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, width - 1, height - 1], outline=(200, 200, 200), width=3)
    text = _FALLBACK_TEXT.get(label, label or '?')
    size = height // 3 if len(text) <= 4 else height // 5
    try:
        font = ImageFont.truetype('arial.ttf', size)
    except OSError:
        font = ImageFont.load_default()
    l, t, r, b = d.textbbox((0, 0), text, font=font)
    d.text(((width - (r - l)) / 2 - l, (height - (b - t)) / 2 - t), text,
           fill=(120, 120, 120) if kind == 'lock' else (240, 240, 240), font=font)
    return img


# ==== ボタンクラス ====
class makeButton:
    def __init__(self, canvas, img_path, dark_path, lock_path, attention_path, area, cmd,
                 oneshot=False, label=None, rearm_on_leave=None):
        self.canvas = canvas
        width = int(area[2] - area[0])
        height = int(area[3] - area[1])
        self.img           = ImageTk.PhotoImage(load_button_image(img_path, width, height, 'normal', label))
        self.img_dark      = ImageTk.PhotoImage(load_button_image(dark_path, width, height, 'active', label))
        self.img_lock      = ImageTk.PhotoImage(load_button_image(lock_path, width, height, 'lock', label))
        self.img_attention = ImageTk.PhotoImage(load_button_image(attention_path, width, height, 'attention', label))
        self.area = area
        self.stay_time  = HOVER_TIME
        self.enter_time = None
        self.clicked    = False
        self.locked     = False
        self.oneshot    = oneshot          # Trueなら視線が外れたら押せる状態に戻る
        # 確定後は一度視線を外すまで再確定しない (同じ要求の繰り返し防止)
        self.rearm_on_leave = (label is not None) if rearm_on_leave is None else rearm_on_leave
        self.need_leave = False
        self.visible    = True
        self.wait_leave = False            # 画面切替直後: 視線が一度外れるまで反応しない
        self.arc_id     = None
        self.arc_radius = ARC_RADIUS
        self.cmd        = cmd
        self.image_id = self.canvas.create_image(area[0], area[1], image=self.img, anchor="nw")

    def _redraw(self):
        img = self.img_lock if self.locked else self.img_dark if self.clicked else self.img
        self.canvas.itemconfig(self.image_id, image=img)

    def _clear_arc(self):
        if self.arc_id:
            self.canvas.delete(self.arc_id)
            self.arc_id = None

    def show(self, wait_leave=True):
        """表示する。選択状態 (clicked) はそのまま残す。"""
        self.visible = True
        self.wait_leave = wait_leave
        self.enter_time = None
        self._redraw()
        self.canvas.itemconfig(self.image_id, state='normal')

    def hide(self):
        """隠す。選択状態 (clicked) はそのまま残す。"""
        self.visible = False
        self.enter_time = None
        self._clear_arc()
        self._redraw()
        self.canvas.itemconfig(self.image_id, state='hidden')

    def lock(self):
        if not self.locked:
            self.locked = True
            self.reset()
            self.canvas.itemconfig(self.image_id, image=self.img_lock)

    def unlock(self):
        if self.locked:
            self.locked = False
            self.reset()

    def reset(self):
        self.enter_time = None
        self.clicked    = False
        if not self.locked:
            self.canvas.itemconfig(self.image_id, image=self.img)
        self._clear_arc()

    def set_dark_state(self):
        self.enter_time = None
        self.clicked = True
        self._clear_arc()
        self.canvas.itemconfig(self.image_id, image=self.img_dark)

    def draw_arc(self, x, y, percent):
        self._clear_arc()
        angle = percent * 3.6
        self.arc_id = self.canvas.create_arc(
            x - self.arc_radius, y - self.arc_radius,
            x + self.arc_radius, y + self.arc_radius,
            start=90, extent=-angle, style='pieslice',
            outline='white', fill='black'
        )

    def update(self, cursor_x, cursor_y):
        if not self.visible:
            return None
        x1, y1, x2, y2 = self.area
        inside = x1 <= cursor_x <= x2 and y1 <= cursor_y <= y2
        if self.wait_leave:
            if inside:
                return None
            self.wait_leave = False
        if self.rearm_on_leave and self.need_leave:
            if inside:
                return None
            self.need_leave = False
        if self.locked:
            return None
        if self.clicked:
            if self.oneshot and not inside:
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
        self.log = []
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.canvas = tk.Canvas(self.root, width=self.width, height=self.height, bg='white',
                                highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)

        # 背景のカメラ画像 (両画面共通)
        self.tk_image = None
        self.latest_cv_frame = None
        self.image_on_canvas = self.canvas.create_image(self.width / 2, self.height / 2, anchor='center')

        self.mode = 'USER'
        self.robot_state = None      # 受信した robot_state そのもの (STOP/USER/HELPER/GAME/ERROR)
        self.obstacle_locks = []

        self.control_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.control_sock.settimeout(0.1)

        self.door = DoorAutoClient(SERVER_HOST, DOOR_PORT, AUTO_FORWARD_SPEED, AUTO_TURN_SPEED,
                                   plan_max_age=AUTO_PLAN_MAX_AGE, segment_gap=AUTO_SEGMENT_GAP,
                                   log=self.logger, use_odom=AUTO_USE_ODOM, stop_time=AUTO_STOP_TIME,
                                   lead_dist=AUTO_LEAD_DIST, lead_yaw=math.radians(AUTO_LEAD_YAW_DEG))

        self.setup_manual_screen()
        self.setup_auto_screen()
        self.screen = None
        self.show_screen(SCREEN_MANUAL)
        self.refresh_locks()

        threading.Thread(target=self.receive_control_data, daemon=True).start()
        threading.Thread(target=self.receive_image_data, daemon=True).start()

        self.check_cursor()

    def calc_area(self, cx, cy, size=BUTTON_SIZE):
        half = size / 2
        return (cx - half, cy - half, cx + half, cy + half)

    def logger(self, cmd):
        if cmd is None:
            return
        self.log.append(str(datetime.now()) + ' ' + cmd)

    # ==== 画面配置 ====
    def setup_manual_screen(self):
        """操作画面: 十字の手動ボタン + 左上に [AUTO] + 左下に自動走行のお知らせ。"""
        W, H, half, m = self.width, self.height, BUTTON_SIZE / 2, DOOR_MARGIN
        button_list = [
            (FORWARD, 2/4, 1/6, 'w'),
            (CCW,     1/4, 3/6, 'a'),
            (CW,      3/4, 3/6, 'd'),
            (STOP,    2/4, 3/6, 's'),
            (BACK,    2/4, 5/6, 'z'),
        ]
        self.button_map = {}
        for path, cx, cy, cmd in button_list:
            area = self.calc_area(cx * W, cy * H)
            self.button_map[cmd] = makeButton(self.canvas, *button_paths(path), area, cmd)

        # 初期状態は STOP
        self.last_activated_button = self.button_map['s']
        self.last_activated_button.set_dark_state()
        self.last_sent_data = 's'

        # 左上 (前進ボタンの左、旋回ボタンの上) に [AUTO]
        left_x1 = W * 2/4 - half - m
        top_y1  = H * 3/6 - half - m
        s = min(DOOR_BUTTON_SIZE, left_x1 - 2 * m, top_y1 - m)
        self.btn_to_auto = makeButton(self.canvas, *button_paths(MODE_AUTO),
                                      self.calc_area(left_x1 / 2, top_y1 / 2, s), 'to_auto', label='auto')

        # 左下: 自動走行側のメッセージ (候補を消した、到着した など) を少しの間出す
        self.notice_bg = self.canvas.create_rectangle(0, 0, 0, 0, fill='black', outline='')
        self.notice_item = self.canvas.create_text(m, H - m, anchor='sw', fill='white',
                                                   width=max(50, left_x1 - m),
                                                   font=('Meiryo', 16, 'bold'), text='')
        self._last_door_msg = self.door.message
        self.notice_until = 0.0

        self.manual_buttons = list(self.button_map.values()) + [self.btn_to_auto]
        self.manual_items = [self.notice_bg, self.notice_item]

    def setup_auto_screen(self):
        """自動走行画面: 左に俯瞰図 (正方形) とメッセージ、右に 3x3 のボタン。
             [DOOR]  .      [MANUAL]
             [1]     [2]    [3]
             [GO]    .      [STOP]
        """
        W, H, m = self.width, self.height, DOOR_MARGIN
        self.map_size = int(max(80, min(H - 3 * m - STATUS_HEIGHT, W * 0.45)))
        self.map_tk = None
        self.map_version = -1
        self.map_bg = self.canvas.create_rectangle(m - 4, m - 4, m + self.map_size + 4, m + self.map_size + 4,
                                                   fill='#202020', outline='#808080')
        self.map_item = self.canvas.create_image(m, m, anchor='nw')
        sy0 = m + self.map_size + m
        self.status_bg = self.canvas.create_rectangle(m - 4, sy0 - 4, m + self.map_size + 4, H - m,
                                                      fill='black', outline='')
        self.status_item = self.canvas.create_text(m + 6, sy0, anchor='nw', fill='white',
                                                   width=self.map_size - 12,
                                                   font=('Meiryo', 18, 'bold'), text='')

        x0, x1 = m + self.map_size + 2 * m, W - m
        y0, y1 = m, H - m
        s = int(min(BUTTON_SIZE, (x1 - x0 - 2 * m) / 3, (y1 - y0 - 2 * m) / 3))

        def area(col, row):
            cx = x0 + (x1 - x0) * (col + 0.5) / 3
            cy = y0 + (y1 - y0) * (row + 0.5) / 3
            return self.calc_area(cx, cy, s)

        self.door_buttons = {}
        self.door_buttons['door_detect'] = makeButton(
            self.canvas, *button_paths(DOOR_DETECT), area(0, 0), 'door_detect', oneshot=True, label='detect')
        for i, path in enumerate([DOOR_CAND1, DOOR_CAND2, DOOR_CAND3], start=1):
            self.door_buttons[f'door_{i}'] = makeButton(
                self.canvas, *button_paths(path), area(i - 1, 1), f'door_{i}', label=str(i))
        self.door_buttons['door_go'] = makeButton(
            self.canvas, *button_paths(DOOR_GO), area(0, 2), 'door_go', label='go')
        self.auto_stop = makeButton(self.canvas, *button_paths(STOP), area(2, 2), 'auto_stop',
                                    label='stop', rearm_on_leave=False)
        self.btn_to_manual = makeButton(self.canvas, *button_paths(MODE_MANUAL), area(2, 0), 'to_manual',
                                        label='manual')

        self.auto_buttons = list(self.door_buttons.values()) + [self.auto_stop, self.btn_to_manual]
        self.auto_items = [self.map_bg, self.map_item, self.status_bg, self.status_item]

    # ==== 画面切替 ====
    def show_screen(self, screen):
        self.screen = screen
        manual = screen == SCREEN_MANUAL
        for b in self.manual_buttons:
            b.show() if manual else b.hide()
        for b in self.auto_buttons:
            b.hide() if manual else b.show()
        for item in self.manual_items:
            self.canvas.itemconfig(item, state='normal' if manual else 'hidden')
        for item in self.auto_items:
            self.canvas.itemconfig(item, state='hidden' if manual else 'normal')
        self.logger(f'screen {screen}')

    def go_auto_screen(self, now):
        self.select_manual_stop()          # 手動の指令を持ち込まない
        self.auto_stop.set_dark_state()
        self.btn_to_manual.reset()
        self.show_screen(SCREEN_AUTO)
        if AUTO_DETECT_ON_ENTER and self.door.state == 'IDLE':
            self.door.request_detect(now)

    def go_manual_screen(self, now):
        if self.door.running:              # 通常は [MANUAL] がロックされているので来ない
            self.door.stop_auto('画面切替')
        self.select_manual_stop()
        self.btn_to_auto.reset()
        self.notice_until = now + NOTICE_TIME
        self.show_screen(SCREEN_MANUAL)

    # ==== 状態の反映 ====
    def select_manual_stop(self):
        """操作画面の STOP を選んだ状態にして、停止を送る。"""
        stop = self.button_map['s']
        if self.last_activated_button and self.last_activated_button is not stop:
            self.last_activated_button.reset()
        stop.set_dark_state()
        self.last_activated_button = stop
        self.last_sent_data = 's'

    def on_auto_end(self, reason, now):
        self.select_manual_stop()
        self.auto_stop.set_dark_state()
        self.door_buttons['door_go'].reset()
        if reason == 'done' and AUTO_RETURN_ON_ARRIVAL and self.screen == SCREEN_AUTO:
            self.go_manual_screen(now)

    def on_door_button(self, cmd, now):
        if cmd == 'door_detect':
            self.door.request_detect(now)
        elif cmd.startswith('door_') and cmd[5:].isdigit():
            if not self.door.select(int(cmd[5:]), now):
                self.door_buttons[cmd].reset()
        elif cmd == 'door_go':
            if self.door.start_auto(now, self.robot_state):
                self.auto_stop.reset()     # 走行中は STOP を視線で押せるようにしておく
                self.last_sent_data = 's'
            else:
                self.door_buttons['door_go'].reset()

    def refresh_locks(self):
        # 手動ボタン: 障害物によるロック
        for cmd, button in self.button_map.items():
            if cmd in self.obstacle_locks:
                button.lock()
            else:
                button.unlock()
        if self.last_activated_button and self.last_activated_button.locked:
            self.last_activated_button = self.button_map['s']
            self.last_activated_button.set_dark_state()
            self.last_sent_data = 's'

        # 自動走行画面のボタン
        now = time.monotonic()
        running = self.door.running
        busy, ranks = self.door.busy, self.door.ranks
        want = {'door_detect': busy,
                'door_go': not running and not self.door.can_start(now, self.robot_state)}
        for i in (1, 2, 3):
            want[f'door_{i}'] = busy or i not in ranks
        for cmd, locked in want.items():
            button = self.door_buttons[cmd]
            was_locked = button.locked
            if locked:
                button.lock()
            else:
                button.unlock()
                if was_locked and cmd == f'door_{self.door.selected}':
                    button.set_dark_state()   # ロック解除で消えた選択表示を戻す
        for i in (1, 2, 3):
            b = self.door_buttons[f'door_{i}']
            if b.clicked and not b.locked and i != self.door.selected:
                b.reset()
        go = self.door_buttons['door_go']
        if running and not go.clicked:
            go.set_dark_state()
        # 走行中は画面を離れられない (STOP で止める)
        if running:
            self.btn_to_manual.lock()
        else:
            self.btn_to_manual.unlock()

    def update_lock_status(self, locked_cmds):
        self.obstacle_locks = list(locked_cmds)
        self.refresh_locks()

    def update_overlay(self, now):
        if self.door.message != self._last_door_msg:
            self._last_door_msg = self.door.message
            self.notice_until = now + NOTICE_TIME

        if self.screen == SCREEN_AUTO:
            lines = self.door.status_lines(now, self.robot_state)
            if self.robot_state is None:
                lines.append('(ロボット状態 未受信)')
            elif self.robot_state in STOP_STATES:
                lines.append(f'ロボット状態: {self.robot_state}')
            self.canvas.itemconfig(self.status_item, text='\n'.join(lines))
            if self.door.map_version != self.map_version and self.door.map_jpeg is not None:
                self.map_version = self.door.map_version
                frame = cv2.imdecode(np.frombuffer(self.door.map_jpeg, np.uint8), cv2.IMREAD_COLOR)
                if frame is not None:
                    pil = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)).resize((self.map_size, self.map_size))
                    self.map_tk = ImageTk.PhotoImage(pil)
                    self.canvas.itemconfig(self.map_item, image=self.map_tk)
            for item in self.auto_items:
                self.canvas.tag_raise(item)
        else:
            show = now < self.notice_until or self.door.state != 'IDLE'
            text = f'自動走行: {self.door.message}' if show else ''
            self.canvas.itemconfig(self.notice_item, text=text)
            bbox = self.canvas.bbox(self.notice_item) if text else None
            if bbox:
                self.canvas.coords(self.notice_bg, bbox[0] - 6, bbox[1] - 4, bbox[2] + 6, bbox[3] + 4)
                self.canvas.itemconfig(self.notice_bg, state='normal')
            else:
                self.canvas.itemconfig(self.notice_bg, state='hidden')
            self.canvas.tag_raise(self.notice_bg)
            self.canvas.tag_raise(self.notice_item)

    # ==== 通信 ====
    def send_command(self, cmd, force=False):
        """Joy相当のデータをUDP送信 (force=True: 自動走行。STOP以外のモードで送る)"""
        if cmd == 'w':   msg = "0.0, 0.15"
        elif cmd == 'z': msg = "0.0, -0.15"
        elif cmd == 'a': msg = "0.25, 0.0"
        elif cmd == 'd': msg = "-0.25, 0.0"
        else:            msg = "0.0, 0.0"

        try:
            if force and self.robot_state not in STOP_STATES:
                self.control_sock.sendto(msg.encode('utf-8'), (SERVER_HOST, CONTROL_PORT))
            elif self.mode in ('USER', 'GAME'):
                self.control_sock.sendto(msg.encode('utf-8'), (SERVER_HOST, CONTROL_PORT))
            else:
                self.control_sock.sendto("0.0, 0.0".encode('utf-8'), (SERVER_HOST, CONTROL_PORT))
        except Exception as e:
            print(f"[送信エラー] {e}")

    def receive_control_data(self):
        """サーバーからの制御データ(状態・障害物)受信"""
        while True:
            try:
                data, _ = self.control_sock.recvfrom(1024)
                msg_str = data.decode('utf-8').replace("'", '"')
                try:
                    obstacle_data = json.loads(msg_str)
                    print(obstacle_data)
                    commands_to_lock = []
                    if obstacle_data.get('obstacle_front') == 1:
                        commands_to_lock.append('w')
                    if obstacle_data.get('obstacle_back') == 1:
                        commands_to_lock.append('z')
                    if obstacle_data.get('obstacle_left') == 1:
                        commands_to_lock.append('a')
                    if obstacle_data.get('obstacle_right') == 1:
                        commands_to_lock.append('d')
                    mode = obstacle_data.get('robot_state')
                    self.robot_state = mode
                    if mode == 'USER':
                        self.mode = 'USER'
                    elif mode == 'GAME':
                        self.mode = 'GAME'
                    else:
                        self.mode = 'HELPER'
                    self.root.after(0, self.update_lock_status, commands_to_lock)
                except (json.JSONDecodeError, TypeError, AttributeError):
                    print(f"[UDP応答] {data.decode('utf-8')}")
            except socket.timeout:
                continue
            except Exception as e:
                print(f"[制御受信エラー] {e}")

    def receive_image_data(self):
        image_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        image_sock.bind(('0.0.0.0', IMAGE_PORT))
        image_sock.settimeout(1.0)
        while True:
            try:
                data, _ = image_sock.recvfrom(65536)
                frame = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
                if frame is not None:
                    self.latest_cv_frame = frame
            except socket.timeout:
                continue
            except Exception as e:
                print(f"[画像受信エラー] {e}")

    def update_image_display(self):
        if self.latest_cv_frame is None:
            return
        try:
            pil_img = Image.fromarray(cv2.cvtColor(self.latest_cv_frame, cv2.COLOR_BGR2RGB))
            img_w, img_h = pil_img.size
            ratio = min(self.width / img_w, self.height / img_h)
            pil_img = pil_img.resize((int(img_w * ratio), int(img_h * ratio)), Image.Resampling.LANCZOS)
            self.tk_image = ImageTk.PhotoImage(image=pil_img)
            self.canvas.itemconfig(self.image_on_canvas, image=self.tk_image)
            self.canvas.lower(self.image_on_canvas)
        except Exception as e:
            print(f"[画像表示エラー] {e}")

    # ==== メインループ ====
    def check_cursor(self):
        x = self.root.winfo_pointerx() - self.root.winfo_rootx()
        y = self.root.winfo_pointery() - self.root.winfo_rooty()
        now = time.monotonic()

        # 受信処理・自動走行の終了
        for name, reason in self.door.poll(now):
            if name == 'auto_end':
                self.on_auto_end(reason, now)
        if self.door.running and self.robot_state in STOP_STATES:
            self.door.stop_auto(f'{self.robot_state}モード')
            self.last_sent_data = 's'

        if self.screen == SCREEN_MANUAL:
            self.update_manual_screen(x, y, now)
        else:
            self.update_auto_screen(x, y, now)
        self.refresh_locks()

        auto_cmd = self.door.current_command(now)   # 走行中は経路の指令
        if auto_cmd is not None:
            self.send_command(auto_cmd, force=True)
        else:
            self.send_command(self.last_sent_data)

        self.update_image_display()
        self.update_overlay(now)
        self.root.after(50, self.check_cursor)

    def update_manual_screen(self, x, y, now):
        activated = None
        for button in self.button_map.values():
            cmd = button.update(x, y)
            if cmd:
                if cmd != 's':
                    self.door.invalidate('手動操作')   # 自機が動くので候補・経路は使えない
                activated = button
                self.last_sent_data = cmd
                self.logger(cmd)
        if activated and self.last_activated_button is not activated:
            if self.last_activated_button:
                self.last_activated_button.reset()
            self.last_activated_button = activated

        if self.btn_to_auto.update(x, y):
            self.logger('to_auto')
            self.go_auto_screen(now)

    def update_auto_screen(self, x, y, now):
        if self.auto_stop.update(x, y):
            self.logger('auto_stop')
            self.door.stop_auto('STOP')
            self.last_sent_data = 's'

        for button in self.door_buttons.values():
            cmd = button.update(x, y)
            if cmd:
                self.logger(cmd)
                self.on_door_button(cmd, now)

        if self.btn_to_manual.update(x, y):
            self.logger('to_manual')
            self.go_manual_screen(now)

    def on_close(self):
        self.door.close()
        self.save_log()
        self.root.destroy()

    def save_log(self):
        if not self.log:
            return
        log_dir = "output"
        os.makedirs(log_dir, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        with open(os.path.join(log_dir, f"mainLOG_{timestamp}.txt"), "w", encoding="utf-8") as f:
            for line in self.log:
                f.write(line + "\n")

    def run(self):
        self.root.mainloop()


# ==== メイン ====
if __name__ == '__main__':
    GUIApp().run()
