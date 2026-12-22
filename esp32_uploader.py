#!/usr/bin/env python3
"""ESP32 Uploader - sekali klik: pilih .ino -> deteksi ESP32 -> compile -> upload -> laporan.

Hanya butuh Python 3.8+ (dengan tkinter). arduino-cli dan paket board ESP32
diunduh otomatis saat pertama kali dipakai.
"""
import json
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path

HOME = Path(os.environ.get("ESP32_UPLOADER_HOME") or Path.home() / "ESP32-Uploader")
CLI_BASE = "https://downloads.arduino.cc/arduino-cli/arduino-cli_latest_"
CORE = "esp32:esp32"
CORE_URL = "https://espressif.github.io/arduino-esp32/package_esp32_index.json"
WINDOWS = os.name == "nt"
WAIT_SECONDS = int(os.environ.get("ESP32_UPLOADER_WAIT", "180"))

# Chip hasil deteksi -> board generik di paket ESP32
BOARDS = {
    "ESP32": "esp32", "ESP32-S2": "esp32s2", "ESP32-S3": "esp32s3",
    "ESP32-C2": "esp32c2", "ESP32-C3": "esp32c3", "ESP32-C5": "esp32c5",
    "ESP32-C6": "esp32c6", "ESP32-C61": "esp32c61", "ESP32-H2": "esp32h2",
    "ESP32-P4": "esp32p4",
}
# Vendor USB yang lazim di board ESP32 (dicoba lebih dulu)
USB_VENDORS = {
    0x303A: "USB bawaan Espressif", 0x10C4: "CP210x", 0x1A86: "CH340/CH9102",
    0x0403: "FTDI", 0x067B: "PL2303",
}

# Library yang sudah pasti untuk header populer, agar tidak salah pilih
KNOWN_LIBRARIES = {
    "DHT.h": "DHT sensor library", "Adafruit_Sensor.h": "Adafruit Unified Sensor",
    "LiquidCrystal_I2C.h": "LiquidCrystal I2C",
}

STEPS = ["Siapkan alat", "Deteksi ESP32", "Compile program", "Upload ke ESP32"]

ERROR_HINTS = [
    (r"permission denied|errno 13",
     "Akses port ditolak. Di Linux jalankan: sudo usermod -aG dialout $USER, lalu login ulang."),
    (r"access is denied|port is busy|resource busy|could not open|PermissionError",
     "Port sedang dipakai aplikasi lain. Tutup Serial Monitor, Arduino IDE, PuTTY, dan sejenisnya."),
    (r"wrong boot mode|failed to connect|no serial data received|timed out waiting for packet",
     "ESP32 tidak masuk mode upload. Tahan tombol BOOT, klik Ulangi, lepaskan saat upload mulai berjalan."),
    (r"no more data to read|stopped responding|serial data stream stopped",
     "Koneksi ke ESP32 terputus di tengah jalan. Tutup Serial Monitor, lepas beban seperti VCC sensor MQ2, "
     "lalu coba kabel atau port USB lain."),
    (r"no space left|not enough space", "Penyimpanan komputer penuh."),
    (r"context deadline|no such host|connection refused|i/o timeout|tls handshake",
     "Internet bermasalah saat mengunduh. Periksa koneksi lalu klik Ulangi."),
]


class Gagal(Exception):
    """Kesalahan yang sudah berupa pesan untuk pengguna."""


# ---------------------------------------------------------------- fungsi murni

def parse_chip(text):
    """Ambil chip, MAC, dan ukuran flash dari keluaran esptool v4/v5."""
    name = r"(ESP32(?:-(?:S2|S3|C2|C3|C5|C61|C6|H2|P4))?)(?![0-9])"
    chip = None
    for prefix in (r"Connected to ", r"Detecting chip type\.*\s*", r"Chip type:\s*", r"Chip is "):
        found = re.search(prefix + name, text)
        if found:
            chip = found.group(1)
            break
    mac = re.search(r"MAC:\s*((?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2})", text)
    flash = re.search(r"Detected flash size:\s*(\d+)MB", text)
    return chip, mac.group(1) if mac else "-", int(flash.group(1)) if flash else None


def parse_ports(text):
    """Ambil port USB serial dari `arduino-cli board list --json`."""
    data = json.loads(text or "{}")
    items = data.get("detected_ports") or [] if isinstance(data, dict) else data
    ports = []
    for item in items:
        port = item.get("port") or {}
        vid = (port.get("properties") or {}).get("vid")
        if port.get("protocol") != "serial" or not vid:
            continue  # port tanpa VID = Bluetooth / port virtual
        ports.append((port["address"], int(vid, 16)))
    return sorted(ports, key=lambda p: p[1] not in USB_VENDORS)


def error_hint(text):
    for pattern, hint in ERROR_HINTS:
        if re.search(pattern, text, re.I):
            return hint
    return None


def compile_errors(text, limit=6):
    lines = [l.strip() for l in text.splitlines() if re.search(r"(?:fatal )?error:", l)]
    return [re.sub(r"^.*[\\/](?=[^\\/]+:\d+)", "", l) for l in lines[:limit]]


def prepare_sketch(ino, workdir):
    """Arduino mewajibkan nama folder = nama file. Bila tidak, salin ke folder sementara."""
    ino = Path(ino)
    name = re.sub(r"[^A-Za-z0-9_-]", "_", ino.stem).strip("_-")[:60] or "sketch"
    if ino.parent.name == ino.stem == name and ino.suffix == ".ino":
        return ino.parent
    dest = Path(workdir) / name
    dest.mkdir(parents=True)
    shutil.copy2(ino, dest / (name + ".ino"))
    # Ikutkan hanya file pendukung yang benar-benar di-include.
    todo, seen = [ino], set()
    while todo:
        current = todo.pop()
        source = current.read_text(encoding="utf-8", errors="replace")
        for inc in re.findall(r'^\s*#\s*include\s*"([^"]+)"', source, re.M):
            header = (current.parent / inc).resolve()
            try:
                rel = header.relative_to(ino.parent.resolve())
            except ValueError:
                continue
            for part in [rel] + [rel.with_suffix(s) for s in (".c", ".cpp")]:
                src = ino.parent.resolve() / part
                if part in seen or not src.is_file():
                    continue
                seen.add(part)
                (dest / part).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest / part)
                todo.append(src)
    if (ino.parent / "partitions.csv").is_file():
        shutil.copy2(ino.parent / "partitions.csv", dest)
    return dest


def rank_libraries(text, header):
    """Urutkan kandidat library: nama cocok, lalu yang resmi mendukung ESP32.

    Library berlabel "avr" tidak dibuang karena sebagian tetap jalan di ESP32.
    """
    stem = Path(header).stem.lower()
    names = []
    for lib in json.loads(text or "{}").get("libraries") or []:
        arch = (lib.get("latest") or {}).get("architectures") or ["*"]
        names.append((lib["name"], not ("*" in arch or "esp32" in arch)))
    plain = lambda text: re.sub(r"[\W_]", "", text.lower())
    return [n for n, _ in sorted(names, key=lambda x: (plain(x[0]) != plain(stem), x[1], len(x[0])))]


def needs_mq2_warning(ino):
    """True bila program memakai sensor MQ2 (pemanasnya membebani daya USB)."""
    return bool(re.search(r"MQ[-_ ]?2(?!\d)", Path(ino).read_text(encoding="utf-8", errors="replace"), re.I))


# ------------------------------------------------------------------- pekerja

class Uploader:
    """Alur kerja. `ui` menyediakan log, step, status, confirm, dan choose."""

    def __init__(self, ui):
        self.ui = ui
        self.cli = None
        self.process = None
        self.esptool = None

    def run(self, args, quiet=False, timeout=None):
        """Jalankan perintah, alirkan keluarannya ke log, kembalikan (kode, teks)."""
        env = dict(os.environ, ARDUINO_LOCALE="en", PYTHONIOENCODING="utf-8",
                   ARDUINO_NETWORK_CONNECTION_TIMEOUT="1800s")
        if not quiet:
            self.ui.log("> " + " ".join(str(a) for a in args[1:]))
        proc = subprocess.Popen(
            [str(a) for a in args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", env=env,
            creationflags=0x08000000 if WINDOWS else 0)
        self.process = proc
        timer = threading.Timer(timeout, proc.kill) if timeout else None
        if timer:
            timer.start()
        output = []
        try:
            for line in proc.stdout:
                output.append(line)
                if not quiet:
                    self.ui.log(line.rstrip())
            code = proc.wait()
        finally:
            if timer:
                timer.cancel()
            self.process = None
        return code, "".join(output)

    def run_json(self, args, timeout=120):
        """Seperti run, tetapi hanya stdout (peringatan di stderr merusak JSON)."""
        env = dict(os.environ, ARDUINO_LOCALE="en")
        try:
            result = subprocess.run(
                [str(self.cli), *args, "--json"], stdin=subprocess.DEVNULL, capture_output=True,
                timeout=timeout, env=env, creationflags=0x08000000 if WINDOWS else 0)
        except subprocess.TimeoutExpired:
            return "{}"
        text = result.stdout.decode("utf-8", "replace")
        try:
            json.loads(text)
            return text
        except ValueError:
            return "{}"

    # --- langkah 1: alat

    def find_cli(self):
        exe = "arduino-cli.exe" if WINDOWS else "arduino-cli"
        candidates = [HOME / "bin" / exe, shutil.which("arduino-cli")]
        inside = Path("resources/app/lib/backend/resources") / exe
        if WINDOWS:
            for var, sub in (("LOCALAPPDATA", "Programs/Arduino IDE"), ("ProgramFiles", "Arduino IDE")):
                if os.environ.get(var):
                    candidates.append(Path(os.environ[var]) / sub / inside)
        elif sys.platform == "darwin":
            candidates.append(Path("/Applications/Arduino IDE.app/Contents/Resources/app/lib/backend/resources") / exe)
        for path in candidates:
            if not path or not Path(path).is_file():
                continue
            try:
                _, out = self.run([path, "version"], quiet=True, timeout=30)
            except OSError:
                continue
            version = re.search(r"Version:\s*(\d+)\.", out)
            if version and int(version.group(1)) >= 1:
                return path
        return None

    def download_cli(self):
        arm = platform.machine().lower() in ("arm64", "aarch64")
        if WINDOWS:
            name = "Windows_64bit.zip" if platform.machine().endswith("64") else "Windows_32bit.zip"
        elif sys.platform == "darwin":
            name = "macOS_ARM64.tar.gz" if arm else "macOS_64bit.tar.gz"
        else:
            name = "Linux_ARM64.tar.gz" if arm else (
                "Linux_ARMv7.tar.gz" if platform.machine().startswith("arm") else "Linux_64bit.tar.gz")
        self.ui.status("Mengunduh arduino-cli (hanya sekali)...")
        bindir = HOME / "bin"
        bindir.mkdir(parents=True, exist_ok=True)
        exe = "arduino-cli.exe" if WINDOWS else "arduino-cli"
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / name
            try:
                with urllib.request.urlopen(CLI_BASE + name, timeout=60) as src, open(archive, "wb") as dst:
                    shutil.copyfileobj(src, dst)
            except OSError as err:
                # Python di macOS sering belum punya sertifikat SSL; curl punya.
                self.ui.log(f"Unduhan langsung gagal ({err}), mencoba curl...")
                curl = shutil.which("curl")
                if not curl or self.run([curl, "-fsSL", "-o", archive, CLI_BASE + name], quiet=True)[0]:
                    raise Gagal("Gagal mengunduh arduino-cli. Periksa koneksi internet lalu klik Ulangi.")
            if name.endswith(".zip"):
                with zipfile.ZipFile(archive) as pack:
                    data = pack.read(exe)
            else:
                with tarfile.open(archive) as pack:
                    data = pack.extractfile(exe).read()
        target = bindir / exe
        target.write_bytes(data)
        target.chmod(0o755)
        return target

    def core_version(self):
        for item in json.loads(self.run_json(["core", "list"])).get("platforms") or []:
            if item.get("id") == CORE and item.get("installed_version"):
                return item["installed_version"]
        return None

    def setup(self):
        self.cli = self.cli or self.find_cli() or self.download_cli()
        version = self.core_version()
        if not version:
            self.ui.status("Mengunduh paket board ESP32. Hanya sekali, tetapi besar dan bisa lama...")
            urls = ["--additional-urls", CORE_URL]
            self.run([self.cli, "core", "update-index", *urls])
            code, out = self.run([self.cli, "core", "install", CORE, *urls])
            version = self.core_version()
            if code or not version:
                raise Gagal(error_hint(out) or "Paket board ESP32 gagal dipasang. Lihat log di bawah.")
        self.ui.log(f"Paket board ESP32 versi {version}")
        _, out = self.run([self.cli, "config", "get", "directories.data"], quiet=True)
        root = Path(out.strip().splitlines()[-1]) / "packages/esp32/tools/esptool_py"
        found = [p for n in ("esptool.exe", "esptool", "esptool.py") for p in root.glob("*/" + n) if p.is_file()]
        if not found:
            raise Gagal("esptool tidak ditemukan di paket ESP32. Pasang ulang paket board ESP32.")
        newest = max(found, key=lambda p: [int(x) for x in re.findall(r"\d+", p.parent.name)])
        self.esptool = [sys.executable, newest] if newest.suffix == ".py" else [newest]
        return version

    # --- langkah 2: deteksi

    def probe(self, address):
        code, out = self.run([*self.esptool, "--port", address, "flash_id"], quiet=True, timeout=40)
        chip, mac, flash = parse_chip(out)
        if chip:
            return {"port": address, "chip": chip, "mac": mac, "flash": flash}, None
        self.ui.log(f"{address}: tidak terbaca sebagai ESP32")
        if "ESP8266" in out:
            return None, f"Board di {address} adalah ESP8266, bukan ESP32."
        return None, error_hint(out) or f"Perangkat di {address} tidak merespons sebagai ESP32."

    def detect(self, wait=WAIT_SECONDS):
        self.ui.status("Mencari ESP32 di port USB...")
        deadline, tried, reason = time.time() + wait, {}, None
        while True:
            ports = parse_ports(self.run_json(["board", "list"]))
            present = {address for address, _ in ports}
            tried = {a: t for a, t in tried.items() if a in present}  # dicabut-pasang = coba lagi
            found = []
            for address, vid in ports:
                if time.time() - tried.get(address, 0) < 10:
                    continue
                self.ui.status(f"Memeriksa {address} ({USB_VENDORS.get(vid, 'USB serial')})...")
                device, problem = self.probe(address)
                tried[address] = time.time()
                if device:
                    device["native"] = vid == 0x303A
                    found.append(device)
                else:
                    reason = problem
            if len(found) == 1:
                return found[0]
            if found:
                labels = [f"{d['port']}  -  {d['chip']}  -  {d['mac']}" for d in found]
                pick = self.ui.choose("Pilih ESP32", "Ada beberapa ESP32. Upload ke yang mana?", labels)
                if pick is None:
                    raise Gagal("Dibatalkan: tidak ada ESP32 yang dipilih.")
                return found[pick]
            if not ports:
                reason = ("ESP32 tidak terdeteksi. Pastikan kabel USB mendukung data (bukan kabel charge saja) "
                          "dan driver CH340 atau CP210x sudah terpasang.")
            if time.time() >= deadline:
                raise Gagal(reason)
            self.ui.status("Menunggu ESP32... " + reason)
            time.sleep(1.5)

    # --- langkah 3: compile

    def install_library(self, header):
        self.ui.status(f"Mencari library untuk {header}...")
        names = [KNOWN_LIBRARIES[header]] if header in KNOWN_LIBRARIES else []
        for query in () if names else (f"provides={header}", f"provides:{header}"):
            names = rank_libraries(self.run_json(["lib", "search", query]), header)
            if names:
                break
        if not names:
            raise Gagal(f"File {header} tidak ditemukan dan tidak ada library resminya. "
                        "Letakkan file itu di folder yang sama dengan .ino, atau pasang library-nya manual.")
        pick = self.ui.choose("Library belum ada", f"Program butuh {header}. Pasang library yang mana?", names[:10])
        if pick is None:
            raise Gagal(f"Dibatalkan: library untuk {header} belum terpasang.")
        self.ui.status(f"Memasang library {names[pick]}...")
        code, out = self.run([self.cli, "lib", "install", names[pick]])
        if code and " " in names[pick]:  # sebagian library terdaftar dengan garis bawah
            code, out = self.run([self.cli, "lib", "install", names[pick].replace(" ", "_")])
        if code:
            raise Gagal(error_hint(out) or f"Library {names[pick]} gagal dipasang.")
        return names[pick]

    def compile(self, sketch, device, build):
        options, extra, notes, handled = {}, [], [], set()
        if device["native"] and device["chip"] != "ESP32":
            options["CDCOnBoot"] = "cdc"  # agar Serial.print tampil lewat USB bawaan
        while True:
            fqbn = f"{CORE}:{BOARDS[device['chip']]}"
            if options:
                fqbn += ":" + ",".join(f"{k}={v}" for k, v in options.items())
            self.ui.status(f"Compile untuk {device['chip']}. Yang pertama bisa beberapa menit...")
            code, out = self.run([self.cli, "compile", "--fqbn", fqbn, "--output-dir", build, *extra, sketch])
            if code == 0:
                size = re.search(r"Sketch uses (\d+) bytes(?: \((\d+)%\))?", out)
                return fqbn, size, notes
            missing = re.search(r"fatal error: ([^\s:]+\.h(?:pp)?): No such file", out)
            if missing and missing.group(1) not in handled:
                handled.add(missing.group(1))
                notes.append(f"Library dipasang: {self.install_library(missing.group(1))}")
            elif "LED_BUILTIN" in out and "not declared" in out and device["chip"] == "ESP32" and not extra:
                extra = ["--build-property", "compiler.cpp.extra_flags=-DLED_BUILTIN=2"]
                notes.append("LED_BUILTIN dianggap GPIO 2 (umum di DevKit)")
            elif (re.search(r"Sketch too big|text section exceeds", out) and (device["flash"] or 0) >= 4
                  and "PartitionScheme" not in options):
                if not self.ui.confirm("Program terlalu besar",
                                       "Program melebihi 1,2 MB. Pakai partisi Huge APP (3 MB)?\n\n"
                                       "Update lewat WiFi (OTA) tidak bisa dipakai, dan data yang tersimpan "
                                       "di SPIFFS/LittleFS ESP32 bisa hilang."):
                    raise Gagal("Program terlalu besar untuk partisi standar.")
                options["PartitionScheme"] = "huge_app"
                notes.append("Partisi: Huge APP (tanpa OTA)")
            else:
                errors = compile_errors(out)
                if errors:
                    raise Gagal("Ada kesalahan di kode program:\n" + "\n".join(errors))
                raise Gagal(error_hint(out) or "Compile gagal. Lihat log di bawah.")

    # --- langkah 4: upload

    def upload(self, sketch, device, fqbn, build):
        out = ""
        fqbn += ("," if fqbn.count(":") == 3 else ":") + "UploadSpeed=115200"  # lambat, tetapi stabil
        for attempt in range(2):
            if attempt:
                self.ui.status("Upload gagal, mencoba sekali lagi...")
                time.sleep(2)
                try:  # nomor port USB bawaan bisa berubah setelah reset
                    again = self.detect(wait=15)
                    if again["mac"] == device["mac"]:
                        device["port"] = again["port"]
                except Gagal as err:
                    self.ui.log(str(err))
            self.ui.status(f"Mengirim program ke {device['port']}. Jangan cabut kabel...")
            code, out = self.run([self.cli, "upload", "-p", device["port"], "--fqbn", fqbn,
                                  "--input-dir", build, sketch])
            if code == 0:
                return "Hash of data verified" in out
        raise Gagal(error_hint(out) or "Upload gagal dua kali. Coba kabel atau port USB lain.")

    def job(self, ino):
        start, report = time.time(), {"File": ino}
        step = 0
        try:
            with tempfile.TemporaryDirectory(prefix="esp32up_", ignore_cleanup_errors=True) \
                    if sys.version_info >= (3, 10) else tempfile.TemporaryDirectory(prefix="esp32up_") as tmp:
                self.ui.step(0, "jalan")
                report["Paket board"] = f"{CORE} {self.setup()}"
                self.ui.step(0, "ok")

                step = 1
                self.ui.step(1, "jalan")
                if needs_mq2_warning(ino):
                    if not self.ui.confirm("Program memakai sensor MQ2",
                                           "Sebelum upload:\n\n1. Cabut USB dan matikan saklar baterai.\n"
                                           "2. Lepas kabel VCC MQ2.\n3. Colokkan lagi USB.\n\nSudah siap?"):
                        raise Gagal("Dibatalkan: siapkan rangkaian MQ2 dulu, lalu klik Ulangi.")
                    report["Setelah upload"] = "cabut USB, pasang lagi VCC MQ2, baru nyalakan alat"
                device = self.detect()
                flash = f", flash {device['flash']} MB" if device["flash"] else ""
                report["Board"] = device["chip"] + flash
                report["Port"], report["MAC"] = device["port"], device["mac"]
                self.ui.step(1, "ok", f"{device['chip']} di {device['port']}")

                step = 2
                self.ui.step(2, "jalan")
                sketch, build = prepare_sketch(ino, tmp), Path(tmp) / "build"
                fqbn, size, notes = self.compile(sketch, device, build)
                if size:
                    percent = f" ({size.group(2)}% ruang program)" if size.group(2) else ""
                    report["Ukuran"] = f"{int(size.group(1)) / 1024:.0f} KB{percent}"
                if notes:
                    report["Catatan"] = "; ".join(notes)
                self.ui.step(2, "ok", report.get("Ukuran", ""))

                step = 3
                self.ui.step(3, "jalan")
                verified = self.upload(sketch, device, fqbn, build)
                report["Port"] = device["port"]
                report["Verifikasi"] = "data di flash cocok" if verified else "upload selesai tanpa error"
                self.ui.step(3, "ok")
            ok, message = True, "Upload berhasil. Program sudah berjalan di ESP32."
        except Gagal as err:
            ok, message = False, str(err)
        except Exception as err:  # jangan biarkan jendela diam tanpa laporan
            ok, message = False, f"Kesalahan tak terduga: {type(err).__name__}: {err}"
        if not ok:
            self.ui.step(step, "gagal")
            report["Gagal di"] = STEPS[step]
        report["Durasi"] = f"{time.time() - start:.0f} detik"
        return ok, message, report


# ------------------------------------------------------------------- tampilan

def save_report(ok, message, report, log):
    folder = HOME / "laporan"
    folder.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    path = folder / f"{now:%Y-%m-%d_%H-%M-%S}_{'berhasil' if ok else 'gagal'}.txt"
    lines = ["LAPORAN UPLOAD ESP32", f"Waktu       : {now:%d-%m-%Y %H:%M:%S}",
             f"Hasil       : {'BERHASIL' if ok else 'GAGAL'}", f"Keterangan  : {message}"]
    lines += [f"{key:<12}: {value}" for key, value in report.items()]
    path.write_text("\n".join(lines) + "\n\n===== LOG =====\n" + log, encoding="utf-8")
    return path


def open_path(path):
    if WINDOWS:
        os.startfile(path)
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])


def main():
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, ttk

    class App:
        COLORS = {"tunggu": "#8a94a3", "jalan": "#1d5fd1", "ok": "#1b7f45", "gagal": "#c0281f"}
        MARKS = {"tunggu": "○", "jalan": "►", "ok": "✔", "gagal": "✖"}

        def __init__(self, root):
            self.root, self.events = root, queue.Queue()
            self.worker, self.busy, self.ino, self.report = Uploader(self), False, None, None
            root.title("ESP32 Uploader")
            root.geometry("720x640")
            root.minsize(560, 480)
            root.protocol("WM_DELETE_WINDOW", self.close)
            box = ttk.Frame(root, padding=16)
            box.pack(fill="both", expand=True)
            self.file = ttk.Label(box, text="Belum ada file dipilih", font=("", 12, "bold"))
            self.file.pack(anchor="w", pady=(0, 10))
            self.rows = []
            for name in STEPS:
                row = tk.Label(box, anchor="w", font=("", 11))
                row.pack(fill="x", pady=2)
                self.rows.append(row)
            self.bar = ttk.Progressbar(box, mode="indeterminate")
            self.bar.pack(fill="x", pady=(10, 6))
            self.info = tk.Label(box, anchor="w", justify="left", wraplength=680, font=("", 11))
            self.info.pack(fill="x", pady=(0, 8))
            box.bind("<Configure>", lambda e: self.info.configure(wraplength=max(e.width - 36, 200)))
            buttons = ttk.Frame(box)
            buttons.pack(fill="x", side="bottom", pady=(10, 0))
            self.pick_button = ttk.Button(buttons, text="Pilih file .ino", command=self.pick)
            self.again_button = ttk.Button(buttons, text="Ulangi", command=self.start)
            self.report_button = ttk.Button(buttons, text="Buka laporan", command=lambda: open_path(self.report))
            for button in (self.pick_button, self.again_button, self.report_button):
                button.pack(side="left", padx=(0, 8))
            self.text = scrolledtext.ScrolledText(box, height=10, font=("Courier", 9), state="disabled", wrap="word")
            self.text.pack(fill="both", expand=True)
            self.reset()
            self.refresh()
            root.after(50, self.pump)
            root.after(200, self.first)

        # Dipanggil dari thread pekerja: semua lewat antrean ke thread utama.
        def log(self, line):
            self.events.put(lambda: self.write(line))

        def status(self, message):
            self.events.put(lambda: self.info.configure(text=message, fg="#1f2933"))

        def step(self, index, state, detail=""):
            self.events.put(lambda: self.mark(index, state, detail))

        def ask(self, dialog):
            done, answer = threading.Event(), []

            def show():
                try:
                    answer.append(dialog())
                finally:
                    done.set()
            self.events.put(show)
            done.wait()
            return answer[0] if answer else None

        def confirm(self, title, message):
            return self.ask(lambda: messagebox.askyesno(title, message, parent=self.root))

        def choose(self, title, message, options):
            return self.ask(lambda: self.choose_dialog(title, message, options))

        # Thread utama.
        def choose_dialog(self, title, message, options):
            window, result = tk.Toplevel(self.root), []
            window.title(title)
            window.transient(self.root)
            ttk.Label(window, text=message, padding=12, wraplength=420).pack(anchor="w")
            listing = tk.Listbox(window, width=60, height=min(len(options), 10), font=("", 11))
            listing.insert("end", *options)
            listing.selection_set(0)
            listing.pack(fill="both", expand=True, padx=12)

            def accept(_=None):
                result.extend(listing.curselection()[:1])
                window.destroy()
            row = ttk.Frame(window, padding=12)
            row.pack(fill="x")
            ttk.Button(row, text="Pilih", command=accept).pack(side="left")
            ttk.Button(row, text="Batal", command=window.destroy).pack(side="left", padx=8)
            listing.bind("<Double-Button-1>", accept)
            listing.bind("<Return>", accept)
            listing.focus_set()
            window.wait_visibility()
            window.grab_set()
            self.root.wait_window(window)
            return result[0] if result else None

        def pump(self):
            try:
                while True:
                    self.events.get_nowait()()
            except queue.Empty:
                pass
            self.root.after(50, self.pump)

        def write(self, line):
            self.text.configure(state="normal")
            self.text.insert("end", line + "\n")
            self.text.see("end")
            self.text.configure(state="disabled")

        def mark(self, index, state, detail=""):
            suffix = f"   ({detail})" if detail else ""
            self.rows[index].configure(text=f"{self.MARKS[state]}  {STEPS[index]}{suffix}", fg=self.COLORS[state])

        def reset(self):
            for index in range(len(STEPS)):
                self.mark(index, "tunggu")
            self.text.configure(state="normal")
            self.text.delete("1.0", "end")
            self.text.configure(state="disabled")

        def refresh(self):
            self.pick_button.configure(state="disabled" if self.busy else "normal")
            self.again_button.configure(state="normal" if self.ino and not self.busy else "disabled")
            self.report_button.configure(state="normal" if self.report and not self.busy else "disabled")

        def first(self):
            if len(sys.argv) > 1 and Path(sys.argv[1]).is_file():
                self.ino = str(Path(sys.argv[1]).resolve())  # file diseret ke ikon
                self.start()
            else:
                self.pick()

        def pick(self):
            path = filedialog.askopenfilename(parent=self.root, title="Pilih program Arduino (.ino)",
                                              filetypes=[("Program Arduino", "*.ino"), ("Semua file", "*.*")])
            if not path:
                self.info.configure(text="Pilih file .ino untuk mulai.")
                return
            self.ino = path
            self.start()

        def start(self):
            self.reset()
            self.file.configure(text=Path(self.ino).name)
            if Path(self.ino).suffix.lower() != ".ino":
                self.info.configure(text="File harus berakhiran .ino.", fg=self.COLORS["gagal"])
                self.ino = None
                self.refresh()
                return
            self.busy = True
            self.refresh()
            self.bar.start(12)
            threading.Thread(target=self.background, daemon=True).start()

        def background(self):
            result = self.worker.job(self.ino)
            self.events.put(lambda: self.finish(*result))

        def finish(self, ok, message, report):
            self.busy = False
            self.bar.stop()
            try:
                self.report = save_report(ok, message, report, self.text.get("1.0", "end"))
            except OSError as err:
                self.report = None
                self.write(f"Laporan tidak bisa disimpan: {err}")
            detail = "\n".join(f"{k}: {v}" for k, v in report.items() if k not in ("File", "Paket board"))
            self.info.configure(text=f"{message}\n\n{detail}", fg=self.COLORS["ok" if ok else "gagal"])
            self.refresh()
            self.root.bell()

        def close(self):
            if self.busy and not messagebox.askyesno(
                    "Masih bekerja", "Proses belum selesai. Tetap tutup?", parent=self.root):
                return
            if self.worker.process:
                self.worker.process.kill()
            self.root.destroy()

    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
