import subprocess
import os
import shutil
import sys

def run_command(command, description):
    print(f"\n[{description}]")
    try:
        # 使用 shell=True 處理 Windows 命令
        process = subprocess.run(command, shell=True, check=True)
        return process.returncode == 0
    except subprocess.CalledProcessError as e:
        print(f"錯誤: {e}")
        return False

VENV_RESTART_FLAG = "COMPILE_USING_VENV"

def main():
    print("===========================================")
    print("  Zuvio Rollcall Bot - 專屬打包工具")
    print("===========================================")

    # 1. 檢查並優先使用 venv
    python_exe = os.path.abspath(sys.executable)
    venv_python = os.path.join("venv", "Scripts", "python.exe") if sys.platform == "win32" else os.path.join("venv", "bin", "python")
    venv_python_abs = os.path.abspath(venv_python)
    already_switched = os.environ.get(VENV_RESTART_FLAG) == "1"

    if os.path.exists(venv_python) and python_exe != venv_python_abs and not already_switched:
        print(f"\n[偵測到 venv] 正在切換至虛擬環境 Python: {venv_python}")
        try:
            env = os.environ.copy()
            env[VENV_RESTART_FLAG] = "1"
            subprocess.run([venv_python_abs, os.path.abspath(sys.argv[0])] + sys.argv[1:], check=True, env=env)
            sys.exit(0)
        except KeyboardInterrupt:
            print("\n[已中止] 使用者已停止切換至 venv。")
            sys.exit(1)
        except subprocess.CalledProcessError as e:
            print(f"切換至 venv 失敗: {e}")
            # 繼續使用當前 python
    elif not os.path.exists("venv"):
        print("\n[偵測不到 venv] 正在建立虛擬環境 venv...")
        try:
            subprocess.run([sys.executable, "-m", "venv", "venv"], check=True)
        except subprocess.CalledProcessError as e:
            print(f"建立虛擬環境失敗: {e}")
            sys.exit(1)

        if not os.path.exists("requirements.txt"):
            print("找不到 requirements.txt，請確認該檔案存在於專案根目錄。\n")
            sys.exit(1)

        if os.path.exists(venv_python):
            print("[venv] 已建立，正在用 venv 的 Python 重新執行打包腳本...")
            try:
                env = os.environ.copy()
                env[VENV_RESTART_FLAG] = "1"
                subprocess.run([venv_python_abs, os.path.abspath(sys.argv[0])] + sys.argv[1:], check=True, env=env)
                sys.exit(0)
            except KeyboardInterrupt:
                print("\n[已中止] 使用者已停止切換至 venv。")
                sys.exit(1)
            except subprocess.CalledProcessError as e:
                print(f"切換至 venv 失敗: {e}")
                sys.exit(1)
        else:
            print("建立 venv 後找不到 venv Python。請確認虛擬環境是否建立成功。")
            sys.exit(1)
    elif already_switched or python_exe == venv_python_abs:
        print("\n[已在 venv 內執行] 繼續進行打包流程...")
    else:
        print(f"\n[偵測到 venv] 正在切換至虛擬環境 Python: {venv_python}")
        try:
            env = os.environ.copy()
            env[VENV_RESTART_FLAG] = "1"
            subprocess.run([venv_python_abs, os.path.abspath(sys.argv[0])] + sys.argv[1:], check=True, env=env)
            sys.exit(0)
        except KeyboardInterrupt:
            print("\n[已中止] 使用者已停止切換至 venv。")
            sys.exit(1)
        except subprocess.CalledProcessError as e:
            print(f"切換至 venv 失敗: {e}")
            # 繼續使用當前 python

    # 2. 確保環境
    print("\n[1/3] 正在準備打包環境...")

    # 升級 pip 並安裝專案相依套件與 PyInstaller
    # 我們假設使用者正在其偏好的環境中執行此腳本
    # 如果在 venv 中執行，這會作用於 venv
    subprocess.run([sys.executable, "-m", "pip", "install", "--upgrade", "pip", "--quiet"], check=True)
    subprocess.run([sys.executable, "-m", "pip", "install", "-r", "requirements.txt", "--quiet"], check=True)
    subprocess.run([sys.executable, "-m", "pip", "install", "pyinstaller", "--quiet"], check=True)

    # 2. 執行打包
    print("\n[2/3] 正在執行打包 (PyInstaller)...")
    print("這可能需要 1 到 2 分鐘，請稍候...")

    pyinstaller_args = [
        "pyinstaller",
        "--noconsole",
        "--onefile",
        "--clean",
        "--name", "Zuvio點名助手",
        "--collect-all", "customtkinter",
        "--collect-all", "tkintermapview",
        "Zuvio.py"
    ]

    # 在 Windows 上，pyinstaller 可能是一個 .exe
    # 使用 sys.executable -m PyInstaller 比較保險
    cmd = [sys.executable, "-m", "PyInstaller"] + pyinstaller_args[1:]
    
    try:
        subprocess.run(cmd, check=True)
    except subprocess.CalledProcessError:
        print("\n[失敗] 打包過程中發生錯誤。")
        input("按 Enter 鍵結束...")
        sys.exit(1)

    # 3. 清理暫存
    print("\n[3/3] 正在清理編譯暫存檔案...")
    
    folders_to_remove = ["build"]
    files_to_remove = ["Zuvio點名助手.spec", "Zuvio.spec"]

    for folder in folders_to_remove:
        if os.path.exists(folder):
            shutil.rmtree(folder)
            print(f"已移除資料夾: {folder}")

    for file in files_to_remove:
        if os.path.exists(file):
            os.remove(file)
            print(f"已移除檔案: {file}")

    print("\n===========================================")
    print("  打包成功！")
    print("  執行檔位置: dist\\Zuvio點名助手.exe")
    print("===========================================")

if __name__ == "__main__":
    main()
