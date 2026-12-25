"""受信した電波のフレームを，種類を問わず約1秒ごとに管理サイトへ知らせる．

警報の送信(read_legacy_dual.pyのsend_queue)とは，スレッドも接続も分ける．ここが
詰まっても失敗しても，警報の送信は遅れない．時刻はラズパイのOSの時計の値をそのまま送り，
サーバーの時計とのずれは，応答に入っているサーバーの時刻から別に推定して添える．
"""
import json
import os
import threading
import time
from collections import deque

GATHER_SEC = 0.15        # 各衛星は同じ秒に届くので，少し待って1通にまとめる
IDLE_BEAT_SEC = 5        # 電波が無くても送り，「電波なし」と「通信断」を区別できるようにする
MAX_FRAMES_PER_BEAT = 300
MAX_PENDING = 1500       # 4〜5衛星で約5分．通信断のあとに，遅れて届いたことが分かる量
RETRY_MAX_SEC = 30
UNSUPPORTED_WAIT_SEC = 300
TIMESYNC_DIR = "/run/systemd/timesync"


def frame_info(frame):
    """UBX-RXM-SFRBXのQZSS L1S(9ワード)なら(PRN, メッセージタイプ)，違えばNone．"""
    if len(frame) != 52 or frame[:7] != b"\xB5\x62\x02\x13\x2C\x00\x05":
        return None
    return frame[7] + 182, frame[16] >> 2


def ntp_synced():
    if not os.path.isdir(TIMESYNC_DIR):
        return None
    return os.path.exists(os.path.join(TIMESYNC_DIR, "synchronized"))


class LiveReporter:
    def __init__(self, sender, wall=time.time, sleep=time.sleep):
        self.sender = sender
        self.wall = wall
        self.sleep = sleep
        self.pending = deque()
        self.dropped = 0
        self.samples = deque(maxlen=60)  # (往復時間ms, サーバー時刻-ラズパイ時刻ms)
        self.failures = 0
        self.cond = threading.Condition()

    def now_ms(self):
        return round(self.wall() * 1000)

    def note(self, received_ms, info, result=None, label=None):
        """受信ループから呼ぶ．積むだけで，通信はしない．"""
        row = [received_ms, info[0], info[1]]
        if result:
            row += [result, label]
        with self.cond:
            if len(self.pending) >= MAX_PENDING:
                self.pending.popleft()
                self.dropped += 1
            self.pending.append(row)
            self.cond.notify()

    def clock(self):
        if not self.samples:
            return None
        rtt, offset = min(self.samples)  # 往復が短い計測ほど，ずれの推定が正確
        return {"offset_ms": round(offset, 1), "rtt_ms": round(rtt, 1)}

    def send_once(self):
        """1通送る．成功ならTrue．失敗したらフレームを戻す．"""
        with self.cond:
            count = min(len(self.pending), MAX_FRAMES_PER_BEAT)
            frames = [self.pending.popleft() for _ in range(count)]
        started = self.wall() * 1000
        ok = self.sender.send({"type": "ReceptionBeat", "v": 1, "sent_at": round(started), "frames": frames,
                               "dropped": self.dropped, "ntp_synced": ntp_synced(), "clock": self.clock()})
        finished = self.wall() * 1000
        if ok:
            self.failures = 0
            try:
                server_ms = float(json.loads(self.sender.last_body)["t"])
                if 0 <= finished - started < 5000:
                    self.samples.append((finished - started, server_ms - (started + finished) / 2))
            except (ValueError, KeyError, TypeError):
                pass
            return True
        self.failures += 1
        with self.cond:
            self.pending.extendleft(reversed(frames))
            while len(self.pending) > MAX_PENDING:
                self.pending.popleft()
                self.dropped += 1
        return False

    def step(self):
        with self.cond:
            if not self.pending:
                self.cond.wait(IDLE_BEAT_SEC)
            waiting = bool(self.pending)
        if waiting:
            self.sleep(GATHER_SEC)
        if self.send_once():
            return
        status = self.sender.last_status
        if status is not None and 400 <= status < 500 and status not in (408, 429):
            # サーバーがまだ対応していない，または認証できない．溜めずに間を空ける
            with self.cond:
                self.pending.clear()
            self.sleep(UNSUPPORTED_WAIT_SEC)
        else:
            self.sleep(min(2 ** min(self.failures, 5), RETRY_MAX_SEC))

    def run(self):
        while True:
            try:
                self.step()
            except Exception as e:  # 表示用の記録なので，何が起きても受信を巻き込まない
                print("⚠️ 受信状況の送信でエラー:", e)
                self.sleep(RETRY_MAX_SEC)
