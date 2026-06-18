import datetime
import logging
import os
import random
import sys
import time
import traceback
import json
import urllib.request
import urllib.error
import queue
import threading
import argparse
import re

from selenium import webdriver
import selenium.webdriver.chrome.webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import (
    NoSuchElementException,
    TimeoutException,
    WebDriverException,
)
from webdriver_manager.chrome import ChromeDriverManager
from selenium.webdriver.chrome.service import Service
import tkintermapview

try:
    import winsound
    BEEP_AVAILABLE = True
except ImportError:
    BEEP_AVAILABLE = False

try:
    import customtkinter as ctk
    import tkinter as tk
    from tkinter import messagebox
    GUI_AVAILABLE = True
    GUI_BASE_CLASS = ctk.CTk
except ImportError:
    GUI_AVAILABLE = False
    GUI_BASE_CLASS = object


# ──────────────────────────────────────────────
# [1] 常數與全域設定 (路徑動態解析，確保 exe 能抓到同目錄設定檔與日誌)
# ──────────────────────────────────────────────
if getattr(sys, 'frozen', False):
    # PyInstaller 打包後的執行檔目錄
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    # 一般 Python 腳本目錄
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

CONFIG_FILE_PATH = os.path.join(BASE_DIR, 'settings.json')
LOG_FILE_PATH = os.path.join(BASE_DIR, 'zuvio_bot.log')

URI = "https://irs.zuvio.com.tw/student5/irs/rollcall/{}"
GUI_LOG_QUEUE = None  # 用於與 GUI 執行緒通訊的日誌佇列


# ──────────────────────────────────────────────
# [2] 日誌模組
# ──────────────────────────────────────────────
logging.basicConfig(
    filename=LOG_FILE_PATH,
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
    encoding='utf-8',
)

def log(msg: str, level: str = 'info'):
    """同時輸出到終端、日誌檔，並在 GUI 模式下傳送到 UI 佇列。"""
    print(msg)
    getattr(logging, level)(msg)
    if GUI_LOG_QUEUE is not None:
        GUI_LOG_QUEUE.put((level, msg))


# ──────────────────────────────────────────────
# [3] Line Bot 通知模組
# ──────────────────────────────────────────────
def send_line(channel_access_token: str, user_id: str, message: str) -> bool:
    """透過 Line Messaging API 傳送純文字訊息。"""
    try:
        # 清理 Token，防止使用者誤貼包含 "Bearer " 字樣的字串
        token = channel_access_token.strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()

        url     = "https://api.line.me/v2/bot/message/push"
        payload = json.dumps({
            "to": user_id,
            "messages": [
                {
                    "type": "text",
                    "text": message
                }
            ]
        }).encode("utf-8")
        
        req = urllib.request.Request(
            url, data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}"
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.getcode() == 200
    except Exception as e:
        log(f"  [Line 發送失敗] {e}", level='warning')
        return False


def verify_line(channel_access_token: str, user_id: str) -> bool:
    msg = "✅ Zuvio 點名助手已啟動！\nLine 通知功能設定成功，點名成功時將會通知您。"
    return send_line(channel_access_token, user_id, msg)


# ──────────────────────────────────────────────
# [3.5] GPS 解析與轉換工具
# ──────────────────────────────────────────────
def parse_gps(gps_str: str):
    """
    將 GPS 字串解析為浮點數 (緯度, 經度)。
    支援兩種格式：
    1. 度分秒 DMS (例如: 25°01'18.6"N 121°27'48.2"E)
    2. 十進位 Decimal (例如: 25.021833, 121.463389)
    """
    gps_str = gps_str.strip()
    
    # 1. 檢查是否為十進位格式: 緯度, 經度 (例如: 25.021833, 121.463389)
    decimal_match = re.match(r'^([-+]?\d+(?:\.\d+)?)\s*,\s*([-+]?\d+(?:\.\d+)?)$', gps_str)
    if decimal_match:
        lat = float(decimal_match.group(1))
        lon = float(decimal_match.group(2))
        return lat, lon
        
    # 2. 檢查是否為度分秒 DMS 格式: 例如 25°01'18.6"N 121°27'48.2"E
    dms_pattern = r'(\d+)\s*[°\s]\s*(\d+)\s*[\'\s]\s*(\d+(?:\.\d+)?)\s*["”\s]\s*([NSns])\s*[,;\s]\s*(\d+)\s*[°\s]\s*(\d+)\s*[\'\s]\s*(\d+(?:\.\d+)?)\s*["”\s]\s*([EWew])'
    dms_match = re.search(dms_pattern, gps_str)
    if dms_match:
        lat_d = float(dms_match.group(1))
        lat_m = float(dms_match.group(2))
        lat_s = float(dms_match.group(3))
        lat_dir = dms_match.group(4).upper()
        
        lat = lat_d + (lat_m / 60.0) + (lat_s / 3600.0)
        if lat_dir == 'S':
            lat = -lat
            
        lon_d = float(dms_match.group(5))
        lon_m = float(dms_match.group(6))
        lon_s = float(dms_match.group(7))
        lon_dir = dms_match.group(8).upper()
        
        lon = lon_d + (lon_m / 60.0) + (lon_s / 3600.0)
        if lon_dir == 'W':
            lon = -lon
            
        return lat, lon
        
    raise ValueError("無法解析 GPS 格式")


# ──────────────────────────────────────────────
# [4] 瀏覽器工廠
# ──────────────────────────────────────────────
def build_driver(lat: float = None, lon: float = None) -> webdriver.Chrome:
    """建立並回傳一個新的 Chrome WebDriver 實例。"""
    options = webdriver.ChromeOptions()
    options.add_argument('--headless=new')
    options.add_argument('--no-sandbox')
    options.add_argument('--disable-dev-shm-usage')
    options.add_argument('--disable-gpu')
    options.add_argument('--disable-software-rasterizer')
    options.add_argument('--window-size=1920,1080')
    options.add_argument('--disable-blink-features=AutomationControlled')
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option('useAutomationExtension', False)
    options.add_argument('log-level=3')

    # 設定 Geolocation 權限為允許 (1: Allow, 2: Block, 0: Ask)
    prefs = {
        "profile.default_content_setting_values.geolocation": 1
    }
    options.add_experimental_option("prefs", prefs)

    driver = None
    errors = []

    # 嘗試方式 1：優先使用 Selenium 4 內建的 Selenium Manager
    try:
        driver = webdriver.Chrome(options=options)
    except Exception as e:
        errors.append(f"Selenium Manager 啟動失敗: {e}")

    # 嘗試方式 2：使用 webdriver_manager 下載並載入驅動
    if driver is None:
        try:
            service = Service(ChromeDriverManager().install())
            driver = webdriver.Chrome(service=service, options=options)
        except Exception as e:
            errors.append(f"webdriver_manager 啟動失敗: {e}")

    if driver is None:
        # 如果皆失敗，則拋出清楚的異常提示，供 GUI/CLI 捕獲
        error_msg = (
            "無法啟動 Chrome 瀏覽器。請確保您已安裝 Google Chrome 瀏覽器。\n"
            "詳細錯誤資訊如下：\n" + "\n".join(errors)
        )
        raise RuntimeError(error_msg)

    driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
        "source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
    })

    if lat is not None and lon is not None:
        driver.execute_cdp_cmd("Emulation.setGeolocationOverride", {
            "latitude": lat,
            "longitude": lon,
            "accuracy": 100
        })

    return driver


def quit_driver(driver: webdriver.Chrome):
    """安全地關閉 driver，忽略已關閉的情況。"""
    try:
        driver.quit()
    except Exception:
        pass


# ──────────────────────────────────────────────
# [5] 自動點名機器人核心類別
# ──────────────────────────────────────────────
class ZuvioBot:
    def __init__(self):
        self.config_file = CONFIG_FILE_PATH
        self.line_token  = None
        self.line_user_id = None
        self.driver      = None
        self.wait        = None
        self.active_start = 8
        self.active_end   = 18
        
        # 執行緒與 GUI 控制變數
        self.stop_event  = threading.Event()
        self.status_cb   = None
        self.courses_cb  = None
        self.monitored_course_ids = None

    # ── 驅動管理 ────────────────────────────────
    def start_driver(self):
        """建立新的 driver 與 WebDriverWait，若啟用 GPS 則傳入模擬座標。"""
        log("[驅動] 正在啟動 Chrome...")
        lat, lon = None, None
        cfg = self.load_config()
        if cfg.get('gps_enabled', False) and cfg.get('gps_str', '').strip():
            try:
                lat, lon = parse_gps(cfg['gps_str'])
                log(f"[驅動] 已啟用 GPS 模擬定位：緯度 {lat:.6f}, 經度 {lon:.6f}")
            except Exception as e:
                log(f"[驅動] GPS 座標解析失敗，將使用系統預設位置.原因: {e}", level='warning')

        self.driver = build_driver(lat, lon)
        self.wait   = WebDriverWait(self.driver, 20)
        log("[驅動] Chrome 啟動完成。")

    def stop_driver(self):
        """安全關閉 driver 並釋放資源。"""
        if self.driver:
            log("[驅動] 正在關閉 Chrome，釋放記憶體...")
            quit_driver(self.driver)
            self.driver = None
            self.wait   = None
            log("[驅動] Chrome 已關閉。")

    # ── 設定管理 ─────────────────────────────
    def setup_config(self) -> dict:
        """命令列模式的首次設定引導。"""
        print("\n[首次設定] 請依照提示輸入相關資訊")
        print("-" * 40)

        email    = input("Zuvio 帳號（Email）: ").strip()
        password = input("Zuvio 密碼         : ").strip()

        print("\n── 點名設定 ──")
        try:
            rollcall_delay = float(input("簽到延遲（分鐘，預設 0）: ").strip() or 0)
        except ValueError:
            rollcall_delay = 0.0

        print("\n── Line Bot 通知設定 ──")
        print("  如果不想設定，直接按 Enter 略過。")
        print("  取得 Channel Access Token：登入 Line Developers 控制台")
        print("  取得 User ID             ：登入 Line Developers 控制台")
        print("-" * 40)

        line_token   = input("Channel Access Token (從 Line Developers 取得): ").strip()
        line_user_id = input("User ID             (例如 U123abc...): ").strip()

        cfg = {
            'user': email, 'pass': password,
            'active_start': 8, 'active_end': 18,
            'rollcall_delay': rollcall_delay,
            'line_token': line_token, 'line_user_id': line_user_id,
        }

        if line_token and line_user_id:
            print("\n正在驗證 Line 設定...")
            if verify_line(line_token, line_user_id):
                print(">>> [成功] Line 通知設定正確！請確認是否收到測試訊息。")
                cfg['line_enabled'] = True
            else:
                print(">>> [警告] Line 驗證失敗，請確認 Token 與 User ID。")
                if input("是否重新輸入？(y/N): ").strip().lower() == 'y':
                    return self.setup_config()
                cfg['line_enabled'] = False
        else:
            print(">>> [略過] 未設定 Line，將不發送通知。")
            cfg['line_enabled'] = False

        with open(self.config_file, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)

        return cfg

    def load_config(self) -> dict:
        """載入設定檔，若不存在則回傳預設值（由主控程式處理 CLI 設定引導）。"""
        if os.path.exists(self.config_file):
            try:
                with open(self.config_file, 'r', encoding='utf-8') as f:
                    cfg = json.load(f)
                
                # 補足預設時段與延遲設定
                if 'active_start' not in cfg:
                    cfg['active_start'] = 8
                if 'active_end' not in cfg:
                    cfg['active_end'] = 18
                if 'rollcall_delay' not in cfg:
                    cfg['rollcall_delay'] = 0.0
                if 'course_gps' not in cfg:
                    cfg['course_gps'] = {}
                if 'saved_locations' not in cfg:
                    cfg['saved_locations'] = {}
                return cfg
            except Exception:
                pass
        
        # 回傳空白/預設設定
        return {
            'user': '',
            'pass': '',
            'active_start': 8,
            'active_end': 18,
            'rollcall_delay': 0.0,
            'gps_enabled': False,
            'gps_str': '',
            'course_gps': {},
            'saved_locations': {},
            'line_token': '',
            'line_user_id': '',
            'line_enabled': False
        }

    # ── 狀態與課程回呼 ───────────────────────────
    def update_status(self, status: str):
        if self.status_cb:
            self.status_cb(status)

    def update_courses(self, courses: dict):
        if self.courses_cb:
            self.courses_cb(courses)

    # ── 可中斷的休眠 ─────────────────────────────
    def sleep_interruptible(self, seconds: float, status_prefix: str = None) -> bool:
        """可隨時被 stop_event 中斷的休眠。可選顯示倒數狀態。"""
        step = 0.5
        slept = 0.0
        while slept < seconds:
            if self.stop_event.is_set():
                return True
            
            if status_prefix and self.status_cb:
                remaining = max(0, int(seconds - slept))
                h = remaining // 3600
                m = (remaining % 3600) // 60
                s = remaining % 60
                if h > 0:
                    time_str = f"{h:02d}:{m:02d}:{s:02d}"
                else:
                    time_str = f"{m:02d}:{s:02d}"
                self.update_status(f"{status_prefix} ({time_str})")

            time.sleep(step)
            slept += step
        return False
    def is_active_time(self) -> bool:
        """判斷現在是否在監控時段內。支援跨午夜 (例如 22:00 到 02:00) 或 24 小時。"""
        # 如果起始與結束相同，且不是 0-24 的情況，視為不監控
        if self.active_start == self.active_end:
            return False
            
        hour = datetime.datetime.now().hour
        if self.active_start < self.active_end:
            # 一般時段 (例如 08:00 - 18:00)
            return self.active_start <= hour < self.active_end
        else:
            # 跨午夜時段 (例如 22:00 - 02:00)
            return hour >= self.active_start or hour < self.active_end

    def sleep_until_next_window(self):
        """計算並等待到下一個監控時段開始，支援 GUI 即時更新倒數。"""
        now = datetime.datetime.now()
        
        # 取得下一個起始點的 datetime 對象
        today_start = now.replace(hour=self.active_start, minute=0, second=0, microsecond=0)
        
        if now < today_start:
            wake_time = today_start
        else:
            # 今天已經過了起始點，找明天的起始點
            wake_time = today_start + datetime.timedelta(days=1)
        
        wait_secs = (wake_time - now).total_seconds()

        log(f"\n[排程] 現在 {now.strftime('%H:%M')}，超出監控時段。")
        log(f"[排程] 下次啟動時間：{wake_time.strftime('%Y-%m-%d %H:%M')}，"
            f"將休眠 {int(wait_secs // 3600)} 小時 {int((wait_secs % 3600) // 60)} 分鐘。\n")

        self.update_status(f"💤 下次啟動：{wake_time.strftime('%H:%M')}")

        while datetime.datetime.now() < wake_time:
            if self.stop_event.is_set():
                break
            remaining = (wake_time - datetime.datetime.now()).total_seconds()
            h = int(remaining // 3600)
            m = int((remaining % 3600) // 60)
            s = int(remaining % 60)
            
            if not self.status_cb:
                print(f"\r  💤 距離下次啟動還有 {h:02d}:{m:02d}:{s:02d} ...", end='', flush=True)
            else:
                self.update_status(f"💤 剩餘時間 {h:02d}:{m:02d}:{s:02d}")
                
            if self.sleep_interruptible(1):
                break
        
        if not self.status_cb:
            print()

    # ── 通知 ────────────────────────────────────
    def notify(self, message: str):
        if self.line_token and self.line_user_id:
            send_line(self.line_token, self.line_user_id, message)

    def notify_startup(self, course_names: list):
        if not (self.line_token and self.line_user_id):
            return
        now_str          = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        course_list_text = '\n'.join(f"  • {name}" for name in course_names)
        msg = (
            f"🚀 Zuvio 點名助手已啟動\n"
            f"時間：{now_str}\n\n"
            f"監控課程（{len(course_names)} 門）：\n"
            f"{course_list_text}\n\n"
            f"監控時段：每日 {self.active_start:02d}:00 – {self.active_end:02d}:00\n"
            f"點名開放時將自動簽到並通知您。"
        )
        if send_line(self.line_token, self.line_user_id, msg):
            log(">>> [Line] 啟動通知已發送。")
        else:
            log(">>> [Line] 啟動通知發送失敗。", level='warning')

    # ── 登入 ────────────────────────────────────
    def login(self, email: str, password: str):
        self.driver.get("https://irs.zuvio.com.tw/")
        self.wait.until(EC.presence_of_element_located((By.ID, "email"))).send_keys(email)
        self.driver.find_element(By.ID, "password").send_keys(password)
        self.driver.execute_script(
            "arguments[0].click();",
            self.driver.find_element(By.ID, "login-btn")
        )

        log("正在驗證登入狀態...")
        self.sleep_interruptible(5)

        if "全部課程" in self.driver.page_source or "我的課表" in self.driver.page_source:
            log(">>> [成功] 登入成功！")
        else:
            log(">>> [失敗] 登入失敗，可能是帳密錯誤或觸發驗證碼。", level='error')
            if not self.status_cb:
                if os.path.exists(self.config_file):
                    os.remove(self.config_file)
                sys.exit(1)
            else:
                raise Exception("登入失敗，請確認帳密。")

    # ── 取得課程 ─────────────────────────────────
    def get_courses(self) -> dict:
        self.driver.get("https://irs.zuvio.com.tw/student5/irs/index")
        elements = self.wait.until(EC.presence_of_all_elements_located(
            (By.CLASS_NAME, 'i-m-p-c-a-c-l-c-b-t-course-name')
        ))
        return {
            x.get_attribute("data-course-id"): x.text
            for x in elements
            if "大學生" not in x.text
        }

    # ── 單次監控 session ─────────────────────────
    def run_session(self, courses: dict):
        # 計算實際監控數量
        active_count = sum(1 for c_id in courses if self.monitored_course_ids is None or c_id in self.monitored_course_ids)
        log(f"[監控] 開始掃描，設定監控 {active_count}/{len(courses)} 門課程。")
        consecutive_driver_errors = 0

        while self.is_active_time() and not self.stop_event.is_set():
            for c_id, c_name in courses.items():
                if self.stop_event.is_set():
                    return
                if not self.is_active_time():
                    log(f"[排程] 已到 {self.active_end:02d}:00，結束本日監控。")
                    return

                # 若限制監控特定課程且此課程不在列表中，則略過
                if self.monitored_course_ids is not None and c_id not in self.monitored_course_ids:
                    continue

                try:
                    # 處理 GPS 模擬 (支援全域與單獨課程綁定)
                    cfg = self.load_config()
                    target_gps = ''
                    gps_type = 'GPS 未啟用'
                    if cfg.get('gps_enabled', False):
                        course_gps_map = cfg.get('course_gps', {})
                        saved_locs = cfg.get('saved_locations', {})
                        
                        if c_id in course_gps_map and course_gps_map[c_id].strip():
                            raw_val = course_gps_map[c_id]
                            # 檢查是否為已存地點的名稱
                            if raw_val in saved_locs:
                                target_gps = saved_locs[raw_val]
                                gps_type = f"常用地點 ({raw_val})"
                            else:
                                target_gps = raw_val
                                gps_type = "課程專屬"
                        else:
                            target_gps = cfg.get('gps_str', '')
                            # 全域也可以支援常用地點名稱 (雖然 UI 沒寫，但為了邏輯一致性)
                            if target_gps in saved_locs:
                                target_gps = saved_locs[target_gps]
                                gps_type = f"常用地點 ({cfg.get('gps_str')})"
                            else:
                                gps_type = "全域預設"

                        if target_gps.strip():
                            try:
                                lat, lon = parse_gps(target_gps)
                                self.driver.execute_cdp_cmd("Emulation.setGeolocationOverride", {
                                    "latitude": lat,
                                    "longitude": lon,
                                    "accuracy": 100
                                })
                            except Exception as e:
                                log(f"[驅動] 課程 {c_name} GPS 切換失敗: {e}", level='warning')
                        else:
                            gps_type = "未設定"

                    self.driver.get(URI.format(c_id))

                    if "簽到開放中" not in self.driver.page_source:
                        consecutive_driver_errors = 0
                        if self.sleep_interruptible(0.5):
                            return
                        continue

                    # 偵測到點名，執行延遲邏輯
                    now_str = datetime.datetime.now().strftime('%H:%M:%S')
                    log(f"[{now_str}] 🎯 {c_name} | 偵測到點名！使用定位: {gps_type} ({target_gps if target_gps.strip() else 'N/A'})")
                    
                    delay_min = cfg.get('rollcall_delay', 0.0)
                    if delay_min > 0:
                        log(f"[{c_name}] 偵測到點名開放！將延遲 {delay_min} 分鐘後自動簽到...")
                        if self.sleep_interruptible(delay_min * 60, status_prefix="⏳ 延遲簽到中"):
                            return
                        # 延遲後重新整理頁面，確認是否仍可簽到
                        self.driver.get(URI.format(c_id))
                        if "簽到開放中" not in self.driver.page_source:
                            log(f"[{c_name}] 延遲結束，但點名已關閉，跳過本次簽到。", level='warning')
                            continue

                    # 嘗試點擊簽到按鈕，並確認點名狀態已改變
                    try:
                        btn = self.driver.find_element(By.ID, "submit-make-rollcall")
                        self.driver.execute_script("arguments[0].click();", btn)

                        # 等待「簽到開放中」字樣消失（代表已簽到或已離開簽到頁面）
                        try:
                            WebDriverWait(self.driver, 8).until(
                                lambda d: "簽到開放中" not in d.page_source
                            )
                            success = True
                        except TimeoutException:
                            # 超時後再檢查常見成功字樣，若看不到則視為可能失敗
                            page = self.driver.page_source
                            if "已簽到" in page or "簽到成功" in page:
                                success = True
                            else:
                                success = False

                        now_str = datetime.datetime.now().strftime('%H:%M:%S')
                        if success:
                            log(f"[{now_str}] ★ {c_name} | 點名成功！")
                        else:
                            log(f"[{now_str}] ⚠️ {c_name} | 點名疑似失敗（第一次假成功），將在下一輪再次檢查。", level='warning')
                            # 不發送通知與 beep，繼續下一課程或下一輪重試
                            continue

                    except NoSuchElementException:
                        log(f"[略過] {c_name}：找不到簽到按鈕，可能尚未開放或頁面結構改變。", level='warning')
                        continue

                    if BEEP_AVAILABLE:
                        winsound.Beep(1500, 800)

                    self.notify(
                        f"📋 Zuvio 點名成功！\n課程：{c_name}\n時間：{now_str}"
                    )
                    consecutive_driver_errors = 0

                except NoSuchElementException:
                    log(
                        f"[略過] {c_name}：找不到簽到按鈕，"
                        "可能尚未開放或頁面結構改變。",
                        level='warning'
                    )

                except TimeoutException:
                    log(
                        f"[略過] {c_name}：頁面載入逾時，等待下一輪重試。",
                        level='warning'
                    )

                except WebDriverException as e:
                    consecutive_driver_errors += 1
                    log(
                        f"[嚴重] WebDriver 錯誤（第 {consecutive_driver_errors} 次）"
                        f"｜課程：{c_name}｜{e}",
                        level='error'
                    )
                    self.notify(
                        f"⚠️ Zuvio Bot 驅動錯誤\n課程：{c_name}\n原因：{str(e)[:200]}"
                    )

                    if consecutive_driver_errors >= 5:
                        log("[致命] 連續 5 次驅動錯誤，提前結束本日監控。", level='critical')
                        self.notify(
                            "🛑 Zuvio Bot 本日監控中止\n"
                            "連續驅動錯誤次數過多，明日將自動重啟。"
                        )
                        return

                except Exception as e:
                    tb = traceback.format_exc()
                    log(f"[未知錯誤] {c_name}：{e}\n{tb}", level='error')
                    self.notify(
                        f"❓ Zuvio Bot 未知錯誤\n課程：{c_name}\n原因：{str(e)[:200]}"
                    )

                if self.sleep_interruptible(2):
                    return

            if self.sleep_interruptible(random.randint(10, 20), status_prefix="🟢 監控中"):
                return

    # ── GUI 模式背景執行主迴圈 ────────────────────
    def run_gui_loop(self):
        """GUI 模式的背景監控執行緒入口。"""
        log("=" * 45)
        log(" Zuvio 自動點名助手 - 開始背景監控")
        log("=" * 45)
        
        while not self.stop_event.is_set():
            if not self.is_active_time():
                self.sleep_until_next_window()
                if self.stop_event.is_set():
                    break
                continue
                
            self.update_status("🔵 啟動 Chrome 中...")
            try:
                self.start_driver()
            except Exception as e:
                log(f"[驅動] Chrome 啟動失敗：{e}", level='error')
                self.update_status("⚠️ 啟動瀏覽器失敗")
                self.sleep_interruptible(10)
                continue
                
            try:
                self.update_status("🟡 登入 Zuvio 中...")
                cfg = self.load_config()
                self.login(cfg['user'], cfg['pass'])
                
                if self.stop_event.is_set():
                    break
                    
                self.update_status("🔵 載入課程清單...")
                course_list = self.get_courses()
                self.monitored_course_ids = cfg.get('monitored_courses', None)
                self.update_courses(course_list)
                
            except Exception as e:
                log(f"[錯誤] 登入或取得課程失敗：{e}", level='error')
                self.update_status("⚠️ 登入或讀取失敗")
                self.stop_driver()
                self.sleep_interruptible(30)
                continue
                
            if self.stop_event.is_set():
                self.stop_driver()
                break
                
            # 印出監控課程
            monitored_names = []
            for c_id, name in course_list.items():
                if self.monitored_course_ids is None or c_id in self.monitored_course_ids:
                    log(f"  • 鎖定監控中: {name}")
                    monitored_names.append(name)
                
            self.notify_startup(monitored_names)
            
            # 開始執行監控 session
            self.update_status("🟢 監控中")
            self.run_session(course_list)
            
            # 關閉瀏覽器，等待下一次排程
            self.stop_driver()
            
            if self.stop_event.is_set():
                break


# ──────────────────────────────────────────────
# [5.5] 地點管理視窗
# ──────────────────────────────────────────────
class LocationManagerWindow(ctk.CTkToplevel):
    def __init__(self, parent):
        super().__init__(parent)
        self.parent = parent
        self.title("常用地點管理")
        self.geometry("500x400")
        
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)
        
        # 頂部新增區域
        self.add_frame = ctk.CTkFrame(self)
        self.add_frame.grid(row=0, column=0, padx=20, pady=20, sticky="ew")
        
        self.name_entry = ctk.CTkEntry(self.add_frame, placeholder_text="地點名稱 (如: 綜合大樓)", width=150)
        self.name_entry.pack(side="left", padx=5, pady=10)
        
        self.coords_entry = ctk.CTkEntry(self.add_frame, placeholder_text="座標 (可從地圖複製)", width=180)
        self.coords_entry.pack(side="left", padx=5, pady=10)
        
        self.add_btn = ctk.CTkButton(self.add_frame, text="新增", width=60, command=self.add_location)
        self.add_btn.pack(side="left", padx=5, pady=10)
        
        # 列表區域
        self.list_frame = ctk.CTkScrollableFrame(self, label_text="已儲存地點")
        self.list_frame.grid(row=1, column=0, padx=20, pady=(0, 20), sticky="nsew")
        
        self.refresh_list()

    def refresh_list(self):
        # 清除舊列表
        for child in self.list_frame.winfo_children():
            child.destroy()
            
        cfg = self.parent.bot.load_config()
        locs = cfg.get('saved_locations', {})
        
        if not locs:
            lbl = ctk.CTkLabel(self.list_frame, text="尚未儲存任何地點", text_color="grey")
            lbl.pack(pady=20)
            return
            
        for name, coords in locs.items():
            item_frame = ctk.CTkFrame(self.list_frame, fg_color="transparent")
            item_frame.pack(fill="x", padx=5, pady=2)
            
            lbl = ctk.CTkLabel(item_frame, text=f"{name}: {coords}", font=ctk.CTkFont(size=12))
            lbl.pack(side="left", padx=5)
            
            del_btn = ctk.CTkButton(
                item_frame, 
                text="刪除", 
                width=50, 
                height=22, 
                fg_color="#C62828", 
                hover_color="#B71C1C",
                command=lambda n=name: self.delete_location(n)
            )
            del_btn.pack(side="right", padx=5)

    def add_location(self):
        name = self.name_entry.get().strip()
        coords = self.coords_entry.get().strip()
        
        if not name or not coords:
            messagebox.showerror("錯誤", "請輸入名稱與座標")
            return
            
        try:
            parse_gps(coords)
        except ValueError:
            messagebox.showerror("錯誤", "座標格式無效")
            return
            
        cfg = self.parent.bot.load_config()
        if 'saved_locations' not in cfg:
            cfg['saved_locations'] = {}
            
        cfg['saved_locations'][name] = coords
        
        with open(self.parent.bot.config_file, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            
        self.name_entry.delete(0, tk.END)
        self.coords_entry.delete(0, tk.END)
        self.refresh_list()
        self.parent.update_saved_loc_combo()
        messagebox.showinfo("成功", f"地點「{name}」已儲存")

    def delete_location(self, name):
        if not messagebox.askyesno("確認", f"確定要刪除地點「{name}」嗎？"):
            return
            
        cfg = self.parent.bot.load_config()
        if 'saved_locations' in cfg and name in cfg['saved_locations']:
            del cfg['saved_locations'][name]
            
            with open(self.parent.bot.config_file, 'w', encoding='utf-8') as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
                
            self.refresh_list()
            self.parent.update_saved_loc_combo()


# ──────────────────────────────────────────────
# [6] CustomTkinter 介面設計類別
# ──────────────────────────────────────────────
class ZuvioGUI(GUI_BASE_CLASS):
    def __init__(self, bot_instance):
        if not GUI_AVAILABLE:
            return
        super().__init__()
        self.bot = bot_instance
        self.bot_thread = None
        
        # 視窗基本設定
        self.title("Zuvio 自動點名助手 - 2026 GUI版")
        self.geometry("980x680")
        self.minsize(900, 600)
        
        # 主題設定
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")
        
        # 註冊執行緒安全的日誌佇列
        global GUI_LOG_QUEUE
        self.log_queue = queue.Queue()
        GUI_LOG_QUEUE = self.log_queue
        
        # 版面配置
        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(0, weight=1)
        self.grid_columnconfigure(1, weight=2)
        
        # 綁定變數
        self.email_var = tk.StringVar()
        self.password_var = tk.StringVar()
        self.start_hour_var = tk.StringVar(value="8")
        self.end_hour_var = tk.StringVar(value="18")
        self.rollcall_delay_var = tk.StringVar(value="0")
        self.line_token_var = tk.StringVar()
        self.line_user_id_var = tk.StringVar()
        self.line_enabled_var = tk.BooleanVar(value=False)
        self.gps_enabled_var = tk.BooleanVar(value=False)
        self.gps_str_var = tk.StringVar()
        self.gps_target_id = None  # None 表示全域，字串表示課程 ID
        self.gps_target_name_var = tk.StringVar(value="[ 全域預設 ]")
        self.status_var = tk.StringVar(value="🔴 已停止")
        
        # 註冊 Bot 的狀態與課程回呼 (確保在主執行緒執行)
        self.bot.status_cb = lambda s: self.after(0, lambda: self.on_bot_status_change(s))
        self.bot.courses_cb = lambda c: self.after(0, lambda: self.on_bot_courses_loaded(c))
        
        # 建立 UI 元件
        self.create_widgets()
        self.load_settings_into_ui()
        
        # 啟動日誌佇列監聽
        self.poll_log_queue()
        
        # 綁定視窗關閉事件
        self.protocol("WM_DELETE_WINDOW", self.on_closing)

    def create_widgets(self):
        # 1. 頂部狀態標題欄 (Row 0, 跨兩欄)
        self.header_frame = ctk.CTkFrame(self, corner_radius=10)
        self.header_frame.grid(row=0, column=0, columnspan=2, padx=15, pady=(15, 10), sticky="ew")
        
        self.title_label = ctk.CTkLabel(
            self.header_frame, 
            text="🚀 Zuvio 自動點名助手", 
            font=ctk.CTkFont(size=22, weight="bold")
        )
        self.title_label.pack(side="left", padx=20, pady=15)
        
        self.subtitle_label = ctk.CTkLabel(
            self.header_frame, 
            text="v1.1 Stable", 
            font=ctk.CTkFont(size=12), 
            text_color="grey"
        )
        self.subtitle_label.pack(side="left", padx=(0, 20), pady=(20, 15))
        
        # 狀態 Badge 容器
        self.status_frame = ctk.CTkFrame(self.header_frame, height=40, fg_color="transparent")
        self.status_frame.pack(side="right", padx=20, pady=10)
        
        self.status_title = ctk.CTkLabel(self.status_frame, text="狀態：", font=ctk.CTkFont(size=14, weight="bold"))
        self.status_title.pack(side="left")
        
        self.status_badge = ctk.CTkLabel(
            self.status_frame, 
            textvariable=self.status_var, 
            font=ctk.CTkFont(size=14, weight="bold"), 
            corner_radius=6, 
            fg_color="#333333", 
            width=150, 
            height=28
        )
        self.status_badge.pack(side="left", padx=5)
        
        # 2. 左側設定欄位 (Row 1, Column 0)
        self.left_frame = ctk.CTkScrollableFrame(self, label_text="⚙️ 系統設定", label_font=ctk.CTkFont(size=14, weight="bold"))
        self.left_frame.grid(row=1, column=0, padx=(15, 7), pady=(0, 15), sticky="nsew")
        
        # Zuvio 帳號設定
        self.acc_lbl = ctk.CTkLabel(self.left_frame, text="Zuvio 帳號設定", font=ctk.CTkFont(size=14, weight="bold"), text_color="#1F6AA5")
        self.acc_lbl.pack(anchor="w", padx=10, pady=(10, 5))
        
        self.email_lbl = ctk.CTkLabel(self.left_frame, text="帳號 (Email)：", font=ctk.CTkFont(size=12))
        self.email_lbl.pack(anchor="w", padx=10, pady=(5, 0))
        self.email_entry = ctk.CTkEntry(self.left_frame, placeholder_text="請輸入 Zuvio 帳號", textvariable=self.email_var, width=240)
        self.email_entry.pack(anchor="w", padx=10, pady=(0, 5))
        
        self.pass_lbl = ctk.CTkLabel(self.left_frame, text="密碼：", font=ctk.CTkFont(size=12))
        self.pass_lbl.pack(anchor="w", padx=10, pady=(5, 0))
        self.password_entry = ctk.CTkEntry(self.left_frame, placeholder_text="請輸入 Zuvio 密碼", textvariable=self.password_var, show="*", width=240)
        self.password_entry.pack(anchor="w", padx=10, pady=(0, 5))
        
        self.show_pass_chk = ctk.CTkCheckBox(self.left_frame, text="顯示密碼", command=self.toggle_password_visibility, font=ctk.CTkFont(size=11))
        self.show_pass_chk.pack(anchor="w", padx=12, pady=2)
        
        # 時段設定
        self.hours_frame = ctk.CTkFrame(self.left_frame, fg_color="transparent")
        self.hours_frame.pack(anchor="w", padx=10, pady=10)
        
        self.start_lbl = ctk.CTkLabel(self.hours_frame, text="監控起點：", font=ctk.CTkFont(size=12))
        self.start_lbl.grid(row=0, column=0, sticky="w", pady=2)
        self.start_combo = ctk.CTkComboBox(self.hours_frame, values=[str(i) for i in range(24)], variable=self.start_hour_var, width=65, height=24)
        self.start_combo.grid(row=0, column=1, sticky="w", pady=2)
        self.start_unit = ctk.CTkLabel(self.hours_frame, text=" 點", font=ctk.CTkFont(size=12))
        self.start_unit.grid(row=0, column=2, sticky="w", pady=2)
        
        self.end_lbl = ctk.CTkLabel(self.hours_frame, text="監控終點：", font=ctk.CTkFont(size=12))
        self.end_lbl.grid(row=1, column=0, sticky="w", pady=2)
        self.end_combo = ctk.CTkComboBox(self.hours_frame, values=[str(i) for i in range(25)], variable=self.end_hour_var, width=65, height=24)
        self.end_combo.grid(row=1, column=1, sticky="w", pady=2)
        self.end_unit = ctk.CTkLabel(self.hours_frame, text=" 點", font=ctk.CTkFont(size=12))
        self.end_unit.grid(row=1, column=2, sticky="w", pady=2)
        
        self.delay_lbl = ctk.CTkLabel(self.hours_frame, text="簽到延遲：", font=ctk.CTkFont(size=12))
        self.delay_lbl.grid(row=2, column=0, sticky="w", pady=2)
        self.delay_entry = ctk.CTkEntry(self.hours_frame, textvariable=self.rollcall_delay_var, width=65, height=24)
        self.delay_entry.grid(row=2, column=1, sticky="w", pady=2)
        self.delay_unit = ctk.CTkLabel(self.hours_frame, text=" 分鐘", font=ctk.CTkFont(size=12))
        self.delay_unit.grid(row=2, column=2, sticky="w", pady=2)
        
        # GPS 定位模擬
        self.gps_divider = ctk.CTkFrame(self.left_frame, height=2, fg_color="#3A3A3A")
        self.gps_divider.pack(fill="x", padx=10, pady=15)
        
        self.gps_lbl = ctk.CTkLabel(self.left_frame, text="📍 GPS 定位模擬", font=ctk.CTkFont(size=14, weight="bold"), text_color="#1F6AA5")
        self.gps_lbl.pack(anchor="w", padx=10, pady=(5, 5))
        
        # GPS 對象提示與重置按鈕
        self.gps_target_frame = ctk.CTkFrame(self.left_frame, fg_color="transparent")
        self.gps_target_frame.pack(anchor="w", padx=10, pady=2, fill="x")
        
        self.gps_target_lbl = ctk.CTkLabel(self.gps_target_frame, text="設定對象：", font=ctk.CTkFont(size=12, weight="bold"))
        self.gps_target_lbl.pack(side="left")
        
        self.gps_target_val = ctk.CTkLabel(self.gps_target_frame, textvariable=self.gps_target_name_var, font=ctk.CTkFont(size=12), text_color="#A3E635")
        self.gps_target_val.pack(side="left", padx=5)
        
        self.gps_reset_btn = ctk.CTkButton(
            self.gps_target_frame, 
            text="回全域", 
            width=50, 
            height=20, 
            font=ctk.CTkFont(size=10), 
            command=self.reset_gps_target
        )
        self.gps_reset_btn.pack(side="right", padx=5)

        self.gps_clear_btn = ctk.CTkButton(
            self.gps_target_frame, 
            text="清除此課", 
            width=50, 
            height=20, 
            font=ctk.CTkFont(size=10), 
            fg_color="#C62828",
            hover_color="#B71C1C",
            command=self.clear_current_course_gps
        )
        self.gps_clear_btn.pack(side="right", padx=5)
        self.gps_clear_btn.configure(state="disabled")

        self.gps_switch = ctk.CTkSwitch(self.left_frame, text="啟用 GPS 模擬", variable=self.gps_enabled_var, font=ctk.CTkFont(size=12))
        self.gps_switch.pack(anchor="w", padx=10, pady=5)
        
        # 常用地點管理按鈕 (移除全域下拉選單，僅保留管理入口)
        self.manage_loc_btn = ctk.CTkButton(
            self.left_frame, 
            text="📁 管理常用地點", 
            width=240, 
            height=28, 
            command=self.open_location_manager,
            fg_color="#333333",
            hover_color="#444444"
        )
        self.manage_loc_btn.pack(anchor="w", padx=10, pady=5)

        self.gps_input_lbl = ctk.CTkLabel(self.left_frame, text="GPS 座標：", font=ctk.CTkFont(size=12))
        self.gps_input_lbl.pack(anchor="w", padx=10, pady=(5, 0))
        
        self.gps_input_frame = ctk.CTkFrame(self.left_frame, fg_color="transparent")
        self.gps_input_frame.pack(anchor="w", padx=10, pady=(0, 5), fill="x")

        self.gps_entry = ctk.CTkEntry(
            self.gps_input_frame, 
            placeholder_text="例如: 22.6504, 120.3277", 
            textvariable=self.gps_str_var, 
            width=180
        )
        self.gps_entry.pack(side="left")
        self.gps_entry.bind("<FocusOut>", lambda e: self.sync_map_from_entry())
        self.gps_entry.bind("<Return>", lambda e: self.sync_map_from_entry())

        self.save_as_loc_btn = ctk.CTkButton(
            self.gps_input_frame, 
            text="💾 存為常用", 
            width=50, 
            height=28, 
            command=self.save_current_as_location,
            font=ctk.CTkFont(size=10)
        )
        self.save_as_loc_btn.pack(side="left", padx=5)

        # 地圖選取器 (增加尺寸並修正滾輪衝突)
        map_bg = self.get_single_color(self.left_frame.cget("fg_color"))
        self.map_container = ctk.CTkFrame(self.left_frame, fg_color="transparent")
        self.map_container.pack(anchor="w", padx=10, pady=10)
        
        self.map_widget = tkintermapview.TkinterMapView(
            self.map_container, 
            width=300, 
            height=300, 
            corner_radius=10,
            bg_color=map_bg
        )
        self.map_widget.pack()
        self.map_widget.set_zoom(15)
        self.map_widget.add_right_click_menu_command(label="在此處放置大頭針", command=self.add_marker_event, pass_coords=True)
        self.map_marker = None
        
        # 回到大頭針按鈕 (放在地圖上)
        self.recenter_btn = ctk.CTkButton(
            self.map_widget, 
            text="🎯", 
            width=30, 
            height=30, 
            corner_radius=15,
            command=self.recenter_on_marker,
            fg_color="#333333",
            hover_color="#555555",
            font=ctk.CTkFont(size=16)
        )
        self.recenter_btn.place(relx=0.95, rely=0.05, anchor="ne")
        
        # 滾輪行為：先解除 tkintermapview 的預設滾輪綁定，改為僅在按住 Ctrl 時才執行地圖縮放
        try:
            self.map_widget.canvas.unbind("<MouseWheel>")
            self.map_widget.canvas.unbind("<Button-4>")
            self.map_widget.canvas.unbind("<Button-5>")
        except Exception:
            pass

        def _map_wheel(event):
            try:
                ctrl_pressed = (event.state & 0x4) != 0
            except Exception:
                ctrl_pressed = False

            if ctrl_pressed:
                try:
                    self.map_widget.mouse_zoom(event)
                except Exception:
                    pass
                return "break"
            # 未按 Ctrl：不處理，讓事件傳遞給父容器（外層滾動）

        # 綁定為取代行為（不使用 add="+"）以避免原始無條件縮放仍被觸發
        self.map_widget.canvas.bind("<MouseWheel>", _map_wheel)

        # 支援在 Linux/X11 上的滾輪（Button-4/5）事件，僅在 Ctrl 時觸發並中斷事件
        def _map_button4(event):
            try:
                if (event.state & 0x4) != 0:
                    self.map_widget.mouse_zoom(event)
                    return "break"
            except Exception:
                pass

        def _map_button5(event):
            try:
                if (event.state & 0x4) != 0:
                    self.map_widget.mouse_zoom(event)
                    return "break"
            except Exception:
                pass

        self.map_widget.canvas.bind("<Button-4>", _map_button4)
        self.map_widget.canvas.bind("<Button-5>", _map_button5)
        
        # 分割線
        self.divider = ctk.CTkFrame(self.left_frame, height=2, fg_color="#3A3A3A")
        self.divider.pack(fill="x", padx=10, pady=15)
        
        # Line 設定
        self.line_lbl = ctk.CTkLabel(self.left_frame, text="Line Bot 通知設定", font=ctk.CTkFont(size=14, weight="bold"), text_color="#1F6AA5")
        self.line_lbl.pack(anchor="w", padx=10, pady=(5, 5))
        
        self.line_switch = ctk.CTkSwitch(self.left_frame, text="啟用 Line 通知", variable=self.line_enabled_var, font=ctk.CTkFont(size=12))
        self.line_switch.pack(anchor="w", padx=10, pady=5)
        
        self.line_token_lbl = ctk.CTkLabel(self.left_frame, text="Channel Access Token：", font=ctk.CTkFont(size=12))
        self.line_token_lbl.pack(anchor="w", padx=10, pady=(5, 0))
        self.line_token_entry = ctk.CTkEntry(self.left_frame, placeholder_text="請貼上 Channel Access Token", textvariable=self.line_token_var, show="*", width=240)
        self.line_token_entry.pack(anchor="w", padx=10, pady=(0, 2))
        
        self.show_line_token_chk = ctk.CTkCheckBox(self.left_frame, text="顯示 Token", command=self.toggle_line_token_visibility, font=ctk.CTkFont(size=11))
        self.show_line_token_chk.pack(anchor="w", padx=12, pady=(0, 5))
        
        self.line_user_lbl = ctk.CTkLabel(self.left_frame, text="User ID：", font=ctk.CTkFont(size=12))
        self.line_user_lbl.pack(anchor="w", padx=10, pady=(5, 0))
        self.line_user_entry = ctk.CTkEntry(self.left_frame, placeholder_text="例如: U123abc...", textvariable=self.line_user_id_var, show="*", width=240)
        self.line_user_entry.pack(anchor="w", padx=10, pady=(0, 2))
        
        self.show_line_user_chk = ctk.CTkCheckBox(self.left_frame, text="顯示 User ID", command=self.toggle_line_user_visibility, font=ctk.CTkFont(size=11))
        self.show_line_user_chk.pack(anchor="w", padx=12, pady=(0, 5))
        
        self.line_test_btn = ctk.CTkButton(self.left_frame, text="測試傳送通知", command=self.test_line_settings, fg_color="#2B2B2B", hover_color="#3A3A3A", font=ctk.CTkFont(size=12))
        self.line_test_btn.pack(anchor="w", padx=10, pady=(8, 15))
        
        # 儲存按鈕
        self.save_btn = ctk.CTkButton(self.left_frame, text="儲存所有設定", command=self.save_settings_from_ui, fg_color="#1F6AA5", font=ctk.CTkFont(weight="bold"))
        self.save_btn.pack(anchor="w", padx=10, pady=(0, 20), fill="x")
        
        # 3. 右側監控與日誌欄 (Row 1, Column 1)
        self.right_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.right_frame.grid(row=1, column=1, padx=(7, 15), pady=(0, 15), sticky="nsew")
        self.right_frame.grid_rowconfigure(1, weight=1)
        self.right_frame.grid_rowconfigure(2, weight=2)
        self.right_frame.grid_columnconfigure(0, weight=1)
        
        # 控制按鈕區
        self.actions_frame = ctk.CTkFrame(self.right_frame, height=50)
        self.actions_frame.grid(row=0, column=0, pady=(0, 10), sticky="ew")
        
        self.start_btn = ctk.CTkButton(
            self.actions_frame, 
            text="▶ 開始自動點名", 
            command=self.start_bot, 
            fg_color="#2E7D32", 
            hover_color="#1B5E20", 
            font=ctk.CTkFont(size=14, weight="bold")
        )
        self.start_btn.pack(side="left", padx=15, pady=10, expand=True, fill="x")
        
        self.stop_btn = ctk.CTkButton(
            self.actions_frame, 
            text="⏹ 停止運行", 
            command=self.stop_bot, 
            fg_color="#C62828", 
            hover_color="#B71C1C", 
            font=ctk.CTkFont(size=14, weight="bold"), 
            state="disabled"
        )
        self.stop_btn.pack(side="left", padx=15, pady=10, expand=True, fill="x")
        
        # 鎖定課程面板
        self.courses_frame = ctk.CTkScrollableFrame(self.right_frame, label_text="🏫 鎖定監控課程", label_font=ctk.CTkFont(size=13, weight="bold"), height=100)
        self.courses_frame.grid(row=1, column=0, pady=(0, 10), sticky="nsew")
        self.courses_no_lbl = ctk.CTkLabel(self.courses_frame, text="（尚未開始監控，未載入課程）", text_color="grey", font=ctk.CTkFont(size=12))
        self.courses_no_lbl.pack(pady=15)
        
        # 日誌面板
        self.console_frame = ctk.CTkFrame(self.right_frame)
        self.console_frame.grid(row=2, column=0, sticky="nsew")
        self.console_frame.grid_rowconfigure(1, weight=1)
        self.console_frame.grid_columnconfigure(0, weight=1)
        
        self.console_lbl = ctk.CTkLabel(self.console_frame, text="📋 運行日誌 (Live Console Logs)", font=ctk.CTkFont(size=12, weight="bold"), anchor="w")
        self.console_lbl.grid(row=0, column=0, padx=10, pady=(5, 2), sticky="w")
        
        self.console_clear_btn = ctk.CTkButton(self.console_frame, text="清除", width=50, height=20, font=ctk.CTkFont(size=10), fg_color="#333333", command=self.clear_console)
        self.console_clear_btn.grid(row=0, column=0, padx=10, pady=(5, 2), sticky="e")
        
        self.console_text = ctk.CTkTextbox(self.console_frame, font=ctk.CTkFont(family="Courier", size=12))
        self.console_text.grid(row=1, column=0, padx=10, pady=(0, 10), sticky="nsew")
        
        # 設定日誌顏色標籤 (Tkinter Text Tag 配置方式)
        self.console_text.tag_config("info", foreground="white")
        self.console_text.tag_config("success", foreground="#A3E635")
        self.console_text.tag_config("warning", foreground="#FACC15")
        self.console_text.tag_config("error", foreground="#F87171")
        self.console_text.tag_config("critical", foreground="#EF4444", background="#7F1D1D")
        self.console_text.configure(state="disabled")

    def toggle_password_visibility(self):
        if self.show_pass_chk.get() == 1:
            self.password_entry.configure(show="")
        else:
            self.password_entry.configure(show="*")

    def toggle_line_token_visibility(self):
        if self.show_line_token_chk.get() == 1:
            self.line_token_entry.configure(show="")
        else:
            self.line_token_entry.configure(show="*")

    def toggle_line_user_visibility(self):
        if self.show_line_user_chk.get() == 1:
            self.line_user_entry.configure(show="")
        else:
            self.line_user_entry.configure(show="*")

    def get_single_color(self, color):
        """處理 CustomTkinter 返回的 'gray86 gray17' 雙色字串。"""
        if isinstance(color, (list, tuple)):
            return color[1] if ctk.get_appearance_mode() == "Dark" else color[0]
        if isinstance(color, str) and " " in color:
            colors = color.split(" ")
            return colors[1] if ctk.get_appearance_mode() == "Dark" else colors[0]
        return color

    def sync_map_from_entry(self):
        """當手動輸入座標時，同步更新地圖位置與大頭針。"""
        gps_str = self.gps_str_var.get().strip()
        if not gps_str:
            return
            
        # 檢查是否為常用地點名稱
        cfg = self.bot.load_config()
        if gps_str in cfg.get('saved_locations', {}):
            gps_str = cfg['saved_locations'][gps_str]
            
        try:
            lat, lon = parse_gps(gps_str)
            self.map_widget.set_position(lat, lon)
            if self.map_marker:
                self.map_marker.set_position(lat, lon)
            else:
                self.map_marker = self.map_widget.set_marker(lat, lon, text="點名位置")
        except Exception:
            pass

    def add_marker_event(self, coords):
        """地圖右鍵選取位置後，更新大頭針與輸入框座標。"""
        lat, lon = coords
        if self.map_marker:
            self.map_marker.set_position(lat, lon)
        else:
            self.map_marker = self.map_widget.set_marker(lat, lon, text="點名位置")
        
        # 更新輸入框顯示 (保留 6 位小數，使用逗號區隔)
        self.gps_str_var.set(f"{lat:.6f}, {lon:.6f}")

    def load_settings_into_ui(self):
        cfg = self.bot.load_config()
        self.email_var.set(cfg.get('user', ''))
        self.password_var.set(cfg.get('pass', ''))
        self.start_hour_var.set(str(cfg.get('active_start', 8)))
        self.end_hour_var.set(str(cfg.get('active_end', 18)))
        self.rollcall_delay_var.set(str(cfg.get('rollcall_delay', 0)))
        self.line_token_var.set(cfg.get('line_token', ''))
        self.line_user_id_var.set(cfg.get('line_user_id', ''))
        self.line_enabled_var.set(cfg.get('line_enabled', False))
        self.gps_enabled_var.set(cfg.get('gps_enabled', False))
        self.gps_str_var.set(cfg.get('gps_str', ''))
        
        # 更新常用地點下拉選單
        self.update_saved_loc_combo()
        
        # 初始化地圖位置
        self.sync_map_from_entry()
        
        # 同步 bot 的變數
        self.bot.active_start = int(self.start_hour_var.get())
        self.bot.active_end = int(self.end_hour_var.get())
        self.bot.line_token = self.line_token_var.get() if self.line_enabled_var.get() else None
        self.bot.line_user_id = self.line_user_id_var.get() if self.line_enabled_var.get() else None

    def update_saved_loc_combo(self):
        """更新所有課程清單中的常用地點下拉選單。"""
        cfg = self.bot.load_config()
        loc_names = list(cfg.get('saved_locations', {}).keys())
        
        if hasattr(self, 'course_loc_combos'):
            full_list = ["預設 (全域)"] + loc_names
            for c_id, combo in self.course_loc_combos.items():
                current = combo.get()
                # 如果目前的選擇不在新清單中，且不是 "自定義"，就設回預設
                if current not in full_list and current != "自定義座標":
                    combo.configure(values=full_list)
                    combo.set("預設 (全域)")
                else:
                    # 如果是自定義，要保留該選項
                    if current == "自定義座標":
                        combo.configure(values=full_list + ["自定義座標"])
                    else:
                        combo.configure(values=full_list)
                    combo.set(current)

    def open_location_manager(self):
        """開啟地點管理視窗。"""
        manager = LocationManagerWindow(self)
        manager.grab_set()

    def save_settings_from_ui(self, show_alert=True) -> bool:
        email = self.email_var.get().strip()
        password = self.password_var.get().strip()
        start_hour = int(self.start_hour_var.get())
        end_hour = int(self.end_hour_var.get())
        try:
            rollcall_delay = float(self.rollcall_delay_var.get())
        except ValueError:
            rollcall_delay = 0.0
            
        line_token = self.line_token_var.get().strip()
        line_user_id = self.line_user_id_var.get().strip()
        line_enabled = self.line_enabled_var.get()
        gps_enabled = self.gps_enabled_var.get()
        gps_str = self.gps_str_var.get().strip()
        
        if not email or not password:
            messagebox.showerror("設定錯誤", "Zuvio 帳號與密碼為必填項目！")
            return False

        if gps_enabled:
            if not gps_str:
                messagebox.showerror("設定錯誤", "已啟用 GPS 模擬，但未輸入 GPS 座標位置！")
                return False
            try:
                parse_gps(gps_str)
            except ValueError as e:
                messagebox.showerror("設定錯誤", f"GPS 座標格式無效！\n{e}")
                return False
            
        cfg = self.bot.load_config()
        
        # 根據目前選擇的對象 (全域或課程) 決定存檔位置
        if self.gps_target_id:
            if 'course_gps' not in cfg:
                cfg['course_gps'] = {}
            cfg['course_gps'][self.gps_target_id] = gps_str
            target_desc = f"課程 {self.gps_target_name_var.get()}"
        else:
            cfg['gps_str'] = gps_str
            target_desc = "全域預設"

        cfg['user'] = email
        cfg['pass'] = password
        cfg['active_start'] = start_hour
        cfg['active_end'] = end_hour
        cfg['rollcall_delay'] = rollcall_delay
        cfg['line_token'] = line_token
        cfg['line_user_id'] = line_user_id
        cfg['line_enabled'] = line_enabled
        cfg['gps_enabled'] = gps_enabled
        # cfg['gps_str'] 已在上方根據對象處理
        
        with open(self.bot.config_file, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            
        # 同步至 bot 實例
        self.bot.active_start = start_hour
        self.bot.active_end = end_hour
        self.bot.line_token = line_token if line_enabled else None
        self.bot.line_user_id = line_user_id if line_enabled else None
        
        if show_alert:
            messagebox.showinfo("成功", f"設定已儲存成功！\n(定位座標已更新至 {target_desc})")
        return True

    def test_line_settings(self):
        token = self.line_token_var.get().strip()
        user_id = self.line_user_id_var.get().strip()
        if not token or not user_id:
            messagebox.showerror("驗證失敗", "請輸入完整的 Channel Access Token 與 User ID。")
            return
            
        self.line_test_btn.configure(state="disabled", text="驗證中...")
        
        # 於背景線程執行 Line 測試，防止 GUI 卡死
        def run_test():
            success = verify_line(token, user_id)
            self.after(0, lambda: self.on_line_test_complete(success))
            
        threading.Thread(target=run_test, daemon=True).start()
        
    def on_line_test_complete(self, success):
        self.line_test_btn.configure(state="normal", text="測試傳送通知")
        if success:
            messagebox.showinfo("成功", "Line 驗證成功！\n請確認您的手機是否收到測試訊息。")
        else:
            messagebox.showerror("失敗", "Line 驗證失敗。\n請檢查 Token 與 User ID 是否正確。")

    def clear_console(self):
        self.console_text.configure(state="normal")
        self.console_text.delete("1.0", tk.END)
        self.console_text.configure(state="disabled")

    def poll_log_queue(self):
        """定時掃描並列印日誌至 GUI 終端機。"""
        while not self.log_queue.empty():
            try:
                level, msg = self.log_queue.get_nowait()
                self.console_text.configure(state="normal")
                
                # 自動判斷日誌級別與關鍵字，渲染不同的顏色
                tag = "info"
                if "點名成功" in msg or "驗證成功" in msg or "啟動完成" in msg or "登入成功" in msg:
                    tag = "success"
                elif level in ("warning", "error", "critical"):
                    tag = level
                elif "錯誤" in msg or "失敗" in msg or "🛑" in msg:
                    tag = "error"
                elif "⚠️" in msg or "警告" in msg or "💤" in msg or "[排程]" in msg:
                    tag = "warning"
                    
                self.console_text.insert(tk.END, f"{msg}\n", tag)
                self.console_text.see(tk.END)
                self.console_text.configure(state="disabled")
            except queue.Empty:
                break
        # 每 100ms 刷新一次
        self.after(100, self.poll_log_queue)

    def recenter_on_marker(self):
        """地圖視角回到目前大頭針的位置。"""
        if self.map_marker:
            pos = self.map_marker.position
            self.map_widget.set_position(pos[0], pos[1])
            self.map_widget.set_zoom(15)

    def save_current_as_location(self):
        """將目前欄位中的座標直接存為常用地點。"""
        coords = self.gps_str_var.get().strip()
        if not coords:
            messagebox.showerror("錯誤", "請先選取座標")
            return
            
        # 如果欄位裡已經是地點名稱，解析出座標
        cfg = self.bot.load_config()
        if coords in cfg.get('saved_locations', {}):
            coords = cfg['saved_locations'][coords]
            
        try:
            parse_gps(coords)
        except ValueError:
            messagebox.showerror("錯誤", "座標格式無效，請重新選取")
            return
            
        # 彈窗詢問名稱
        name = ctk.CTkInputDialog(text="請輸入常用地點名稱：", title="存為常用地點").get_input()
        if not name:
            return
            
        cfg = self.bot.load_config()
        if 'saved_locations' not in cfg:
            cfg['saved_locations'] = {}
        cfg['saved_locations'][name] = coords
        
        with open(self.bot.config_file, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            
        self.update_saved_loc_combo()
        log(f"[設定] 地點「{name}」已從地圖直接存入常用清單")
        messagebox.showinfo("成功", f"地點「{name}」已存入常用清單")

    def select_course_for_gps(self, course_id, course_name):
        """點擊課程旁的 GPS 按鈕，切換至編輯該課程的專屬座標。"""
        self.gps_target_id = course_id
        self.gps_target_name_var.set(f"[ {course_name} ]")
        self.gps_clear_btn.configure(state="normal")
        
        cfg = self.bot.load_config()
        course_gps = cfg.get('course_gps', {}).get(course_id, "")
        
        # 若該課程尚未設定，預設使用全域座標
        if not course_gps:
            course_gps = cfg.get('gps_str', "")
            
        # 若儲存的是地點名稱，解析出實際座標填入欄位
        saved_locs = cfg.get('saved_locations', {})
        if course_gps in saved_locs:
            course_gps = saved_locs[course_gps]
            
        self.gps_str_var.set(course_gps)
        self.sync_map_from_entry()
        log(f"[設定] 切換至設定課程座標：{course_name}")

    def reset_gps_target(self):
        """回到全域座標設定模式。"""
        self.gps_target_id = None
        self.gps_target_name_var.set("[ 全域預設 ]")
        self.gps_clear_btn.configure(state="disabled")
        
        cfg = self.bot.load_config()
        self.gps_str_var.set(cfg.get('gps_str', ''))
        self.sync_map_from_entry()
        log("[設定] 已回到全域預設座標設定")

    def clear_current_course_gps(self):
        """清除當前所選課程的專屬座標綁定。"""
        if not self.gps_target_id:
            return
            
        if not messagebox.askyesno("確認", f"確定要清除課程「{self.gps_target_name_var.get()}」的專屬座標綁定嗎？\n清除後將會使用全域預設座標。"):
            return
            
        cfg = self.bot.load_config()
        if 'course_gps' in cfg and self.gps_target_id in cfg['course_gps']:
            del cfg['course_gps'][self.gps_target_id]
            
            with open(self.bot.config_file, 'w', encoding='utf-8') as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
            
            log(f"[設定] 已清除課程 {self.gps_target_name_var.get()} 的專屬座標")
            self.reset_gps_target()
            messagebox.showinfo("成功", "課程專屬座標已清除。")

    def on_bot_status_change(self, status):
        self.status_var.set(status)
        # 動態調整 Badge 顏色
        if "監控中" in status:
            self.status_badge.configure(fg_color="#1B5E20", text_color="#A3E635")
        elif "休眠" in status or "排程" in status or "時間" in status or "剩餘" in status or "下次" in status:
            self.status_badge.configure(fg_color="#E65100", text_color="#FFE082")
        elif "錯誤" in status or "失敗" in status:
            self.status_badge.configure(fg_color="#B71C1C", text_color="#FF8A80")
        elif "已停止" in status:
            self.status_badge.configure(fg_color="#333333", text_color="white")
        else:
            self.status_badge.configure(fg_color="#0D47A1", text_color="#90CAF9")

    def on_bot_courses_loaded(self, courses):
        # 清除舊元件
        for child in self.courses_frame.winfo_children():
            child.destroy()
            
        if not courses:
            lbl = ctk.CTkLabel(self.courses_frame, text="（無監控中課程）", text_color="grey", font=ctk.CTkFont(size=12))
            lbl.pack(pady=15)
            return
            
        # 用於儲存核取方塊對應變數的字典
        self.course_checkboxes = {}
        self.course_loc_combos = {}
        
        cfg = self.bot.load_config()
        saved_loc_names = ["預設 (全域)"] + list(cfg.get('saved_locations', {}).keys())
        course_gps_map = cfg.get('course_gps', {})

        # 若 bot.monitored_course_ids 為空或尚未設定，預設全選
        if self.bot.monitored_course_ids is None:
            self.bot.monitored_course_ids = list(courses.keys())
            
        for c_id, c_name in courses.items():
            var = tk.BooleanVar(value=(c_id in self.bot.monitored_course_ids))
            
            row_frame = ctk.CTkFrame(self.courses_frame, fg_color="transparent")
            row_frame.pack(fill="x", padx=10, pady=2)
            
            chk = ctk.CTkCheckBox(
                row_frame, 
                text=f"{c_name}", 
                variable=var,
                font=ctk.CTkFont(size=12),
                command=self.on_course_check_toggled
            )
            chk.pack(side="left", fill="x", expand=True)
            
            # 常用地點快速選擇下拉選單
            current_loc = course_gps_map.get(c_id, "預設 (全域)")
            # 如果是座標而不是名稱，就顯示 "自定義"
            if current_loc not in saved_loc_names and current_loc != "預設 (全域)":
                display_loc = "自定義座標"
                actual_values = saved_loc_names + ["自定義座標"]
            else:
                display_loc = current_loc
                actual_values = saved_loc_names

            loc_combo = ctk.CTkComboBox(
                row_frame,
                values=actual_values,
                width=110,
                height=22,
                font=ctk.CTkFont(size=10),
                command=lambda choice, cid=c_id: self.on_course_loc_changed(cid, choice)
            )
            loc_combo.set(display_loc)
            loc_combo.pack(side="right", padx=5)
            self.course_loc_combos[c_id] = loc_combo
            
            self.course_checkboxes[c_id] = var

    def on_course_loc_changed(self, course_id, choice):
        """當課程旁的下拉選單改變時，立即更新設定。"""
        cfg = self.bot.load_config()
        if 'course_gps' not in cfg:
            cfg['course_gps'] = {}
            
        if choice == "預設 (全域)":
            if course_id in cfg['course_gps']:
                del cfg['course_gps'][course_id]
        elif choice == "自定義座標":
            # 如果是自定義，不從下拉選單直接修改，需透過 📍 按鈕
            pass
        else:
            cfg['course_gps'][course_id] = choice
            
        with open(self.bot.config_file, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            
        log(f"[設定] 課程地點已更新：{choice}")
        
        # 如果目前正在編輯該課程的 GPS，同步更新介面
        if self.gps_target_id == course_id:
            if choice == "預設 (全域)":
                self.reset_gps_target()
            else:
                # 解析地點名稱為實際座標再顯示
                resolved_gps = cfg.get('saved_locations', {}).get(choice, choice)
                self.gps_str_var.set(resolved_gps)
                self.sync_map_from_entry()

    def on_course_check_toggled(self):
        checked_ids = []
        for c_id, var in self.course_checkboxes.items():
            if var.get():
                checked_ids.append(c_id)
                
        # 即時同步至 bot 的監控目標
        self.bot.monitored_course_ids = checked_ids
        
        # 動態更新 settings.json 存檔
        try:
            cfg = self.bot.load_config()
            cfg['monitored_courses'] = checked_ids
            with open(self.bot.config_file, 'w', encoding='utf-8') as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
        except Exception as e:
            log(f"[設定] 儲存選取課程失敗: {e}", level='warning')

    def start_bot(self):
        # 自動存檔，確保背景執行緒讀到最新畫面輸入（不跳出成功提示）
        if not self.save_settings_from_ui(show_alert=False):
            return
            
        self.bot.stop_event.clear()
        
        # 禁用設定欄位，避免監控中修改
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.email_entry.configure(state="disabled")
        self.password_entry.configure(state="disabled")
        self.start_combo.configure(state="disabled")
        self.end_combo.configure(state="disabled")
        self.delay_entry.configure(state="disabled")
        self.line_token_entry.configure(state="disabled")
        self.line_user_entry.configure(state="disabled")
        self.line_switch.configure(state="disabled")
        self.gps_switch.configure(state="disabled")
        self.gps_entry.configure(state="disabled")
        self.save_btn.configure(state="disabled")
        self.line_test_btn.configure(state="disabled")
        self.show_line_token_chk.configure(state="disabled")
        self.show_line_user_chk.configure(state="disabled")
        
        self.status_var.set("🔵 啟動中...")
        self.on_bot_status_change("🔵 啟動中...")
        
        # 啟動背景執行緒
        self.bot_thread = threading.Thread(target=self.run_bot_thread, daemon=True)
        self.bot_thread.start()
        
    def run_bot_thread(self):
        try:
            self.bot.run_gui_loop()
        except Exception as e:
            log(f"[系統致命錯誤] {e}", level='critical')
        finally:
            self.after(0, self.on_bot_thread_finish)
            
    def on_bot_thread_finish(self):
        # 恢復設定欄位
        self.start_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        self.email_entry.configure(state="normal")
        self.password_entry.configure(state="normal")
        self.start_combo.configure(state="normal")
        self.end_combo.configure(state="normal")
        self.delay_entry.configure(state="normal")
        self.line_token_entry.configure(state="normal")
        self.line_user_entry.configure(state="normal")
        self.line_switch.configure(state="normal")
        self.gps_switch.configure(state="normal")
        self.gps_entry.configure(state="normal")
        self.save_btn.configure(state="normal")
        self.line_test_btn.configure(state="normal")
        self.show_line_token_chk.configure(state="normal")
        self.show_line_user_chk.configure(state="normal")
        
        self.status_var.set("🔴 已停止")
        self.on_bot_status_change("🔴 已停止")

    def stop_bot(self):
        log("\n🛑 正在接收中斷訊號，停止運行中...")
        self.status_var.set("🟡 停止中...")
        self.on_bot_status_change("🟡 停止中...")
        self.stop_btn.configure(state="disabled")
        self.bot.stop_event.set()

    def on_closing(self):
        if self.stop_btn.cget("state") == "normal":
            if messagebox.askokcancel("關閉程式", "Zuvio 點名助手正在運行中，確定要結束程式嗎？"):
                self.bot.stop_event.set()
                self.bot.stop_driver()
                self.destroy()
        else:
            self.bot.stop_driver()
            self.destroy()


# ──────────────────────────────────────────────
# [7] 啟動入口
# ──────────────────────────────────────────────
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Zuvio 自動點名助手")
    parser.add_argument("--cli", action="store_true", help="以命令列 (CLI) 模式啟動")
    args = parser.parse_args()

    # 如果指定 --cli，或是環境不支援 GUI（未安裝 customtkinter），則走命令列模式
    if args.cli or not GUI_AVAILABLE:
        if not GUI_AVAILABLE and not args.cli:
            print("\n⚠️ 偵測到未安裝 customtkinter，將以命令列 (CLI) 模式啟動。")
            print("💡 若要使用精美圖形介面 (GUI)，請執行: pip install customtkinter\n")
            
        os.system('cls' if os.name == 'nt' else 'clear')
        print("=" * 45)
        print(" Zuvio 自動點名助手 - 2026 重構穩定版 (CLI)")
        print("=" * 45)

        bot = ZuvioBot()

        # 讀取設定 (CLI)
        cfg = bot.load_config()
        if not cfg.get('user') or not cfg.get('pass'):
            cfg = bot.setup_config()
            
        bot.line_token   = cfg.get('line_token')   if cfg.get('line_enabled') else None
        bot.line_user_id = cfg.get('line_user_id') if cfg.get('line_enabled') else None
        bot.active_start = cfg.get('active_start', 8)
        bot.active_end   = cfg.get('active_end', 18)

        # 若現在不在時段內，先等待，不需要啟動 driver
        if not bot.is_active_time():
            log(f"[排程] 現在 {datetime.datetime.now().hour:02d} 點，不在監控時段（{bot.active_start:02d}:00–{bot.active_end:02d}:00）。")
            bot.sleep_until_next_window()

        # ── 主排程迴圈 ──────────────────────────────
        try:
            while True:
                # 進入時段：啟動 driver、登入、取得課程、開始監控
                log("\n[排程] 進入監控時段，啟動 Chrome...")
                try:
                    bot.start_driver()
                    bot.login(cfg['user'], cfg['pass'])
                    course_list = bot.get_courses()
                    bot.monitored_course_ids = cfg.get('monitored_courses', None)
                except Exception as e:
                    log(f"[錯誤] 啟動或登入失敗：{e}", level='error')
                    bot.stop_driver()
                    bot.sleep_until_next_window()
                    continue

                print()
                monitored_names = []
                for c_id, name in course_list.items():
                    if bot.monitored_course_ids is None or c_id in bot.monitored_course_ids:
                        print(f" - 鎖定監控中: {name}")
                        monitored_names.append(name)

                bot.notify_startup(monitored_names)

                # 執行本日監控（直到 18:00 或發生嚴重錯誤後 return）
                bot.run_session(course_list)

                # 監控結束，關閉 driver 釋放資源，等到明天
                bot.stop_driver()
                bot.sleep_until_next_window()

        except KeyboardInterrupt:
            log("\n[結束] 收到中斷信號，程式正在關閉...")
            bot.notify("🔴 Zuvio Bot 已手動關閉\n若要繼續監控請重新啟動。")
        finally:
            bot.stop_driver()
            log("[結束] 程式已安全退出。")
    else:
        # 啟動 GUI 介面模式
        bot = ZuvioBot()
        app = ZuvioGUI(bot)
        app.mainloop()