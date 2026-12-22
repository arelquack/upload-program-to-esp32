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


# Kode kegagalan: penyebab yang mudah disebut + langkah perbaikan, dicocokkan dari pesan Gagal.
FAILURES = [
    ("DIBATALKAN", r"^Dibatalkan", "Proses dibatalkan",
     ["Siapkan yang diminta, lalu klik Ulangi."]),
    ("USB-TIDAK-TERBACA", r"ESP32 tidak terdeteksi", "ESP32 tidak terbaca di port USB",
     ["Pastikan kabelnya kabel DATA (coba kabel HP yang biasa dipakai transfer file).",
      "Buka Device Manager > Ports (COM & LPT). Kalau muncul 'Unknown device' atau tanda seru kuning, "
      "pasang driver CH340 atau CP210x sesuai chip di dekat port USB board.",
      "Colok ke port USB lain di laptop, jangan lewat hub.", "Klik Ulangi."]),
    ("PORT-SIBUK", r"Port sedang dipakai|Akses port ditolak", "Port USB sedang dipakai aplikasi lain",
     ["Di dashboard Monitor klik Putuskan, atau tutup jendelanya.",
      "Tutup Arduino IDE, Serial Monitor, PuTTY, dan sejenisnya.", "Klik Ulangi."]),
    ("BUKAN-ESP32", r"ESP8266", "Board yang tercolok bukan ESP32",
     ["Pastikan yang dicolok adalah board ESP32."]),
    ("MODE-UPLOAD", r"tidak masuk mode upload|tidak merespons sebagai ESP32", "ESP32 tidak mau masuk mode upload",
     ["Tahan tombol BOOT di board ESP32.", "Sambil menahan, klik Ulangi.",
      "Lepas tombol BOOT saat persentase upload mulai berjalan."]),
    ("KONEKSI-PUTUS", r"terputus di tengah|Upload gagal dua kali", "Koneksi USB putus saat upload",
     ["Lepas kabel VCC sensor MQ2 (pemanasnya menyedot daya).", "Tutup dashboard Monitor / Serial Monitor.",
      "Coba kabel atau port USB lain.", "Klik Ulangi."]),
    ("INTERNET", r"Internet bermasalah|Gagal mengunduh", "Unduhan gagal karena internet",
     ["Periksa koneksi internet.", "Klik Ulangi. Bagian yang sudah terunduh tidak diunduh ulang."]),
    ("DISK-PENUH", r"Penyimpanan komputer penuh", "Ruang penyimpanan laptop penuh",
     ["Kosongkan minimal 3 GB di drive C:.", "Klik Ulangi."]),
    ("PAKET-BOARD", r"Paket board ESP32 gagal|esptool tidak ditemukan", "Paket board ESP32 gagal dipasang",
     ["Periksa internet dan ruang disk.", "Klik Ulangi.",
      "Masih gagal? Klik 'Salin laporan untuk Claude' dan kirimkan."]),
    ("LIBRARY", r"[Ll]ibrary", "Library program tidak bisa dipasang",
     ["Periksa internet, lalu klik Ulangi.", "Masih gagal? Klik 'Salin laporan untuk Claude' dan kirimkan."]),
    ("PROGRAM-TERLALU-BESAR", r"terlalu besar", "Program terlalu besar untuk ESP32 ini",
     ["Klik 'Salin laporan untuk Claude' dan kirimkan."]),
    ("KODE-PROGRAM", r"kesalahan di kode|Compile gagal", "Ada kesalahan di kode program (bukan di board/kabel)",
     ["Klik 'Salin laporan untuk Claude' dan kirimkan; kodenya yang perlu diperbaiki."]),
]
OTHER_FAILURE = ("LAINNYA", "", "Kegagalan yang belum dikenali",
                 ["Klik 'Salin laporan untuk Claude' dan kirimkan."])

DOWNLOAD_RE = re.compile(r"(?:^|\s)(\S+)\s+([\d.]+)\s*([KMG]i)?B\s*/\s*([\d.]+)\s*([KMG]i)?B\s+([\d.]+)%")
WRITE_RE = re.compile(r"Writing at 0x[0-9a-fA-F]+.*?(\d+(?:\.\d+)?)\s?%")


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


def classify_failure(message):
    """Pesan Gagal -> (kode, judul, langkah perbaikan)."""
    for code, pattern, title, steps in FAILURES:
        if re.search(pattern, message or ""):
            return code, title, steps
    return OTHER_FAILURE[0], OTHER_FAILURE[2], OTHER_FAILURE[3]


def parse_progress(line):
    """Baris progres arduino-cli / esptool -> dict, atau None bila bukan baris progres."""
    found = DOWNLOAD_RE.search(line)
    if found:
        scale = {None: 1 / 2**20, "Ki": 1 / 1024, "Mi": 1, "Gi": 1024}
        return {"kind": "unduh", "name": found.group(1), "pct": float(found.group(6)),
                "done": float(found.group(2)) * scale[found.group(3)],
                "total": float(found.group(4)) * scale[found.group(5)]}
    found = WRITE_RE.search(line)
    if found:
        return {"kind": "tulis", "pct": float(found.group(1))}
    return None


def build_report(ok, message, report, sysinfo, ports, log, tail=60):
    """Laporan ringkas yang jelas dibaca orang dan mudah dikirim (juga ke Claude)."""
    lines = [f"=== LAPORAN UPLOAD ESP32: {'BERHASIL' if ok else 'GAGAL'} ===",
             f"Waktu       : {datetime.now():%d-%m-%Y %H:%M:%S}"]
    if not ok:
        code, title, _ = classify_failure(message)
        lines += [f"Kode        : {code} ({title})", f"Gagal di    : {report.get('Gagal di', '-')}"]
    lines.append("Pesan       : " + (message or "-").replace("\n", "\n              "))
    lines += [f"{k:<12}: {v}" for k, v in report.items() if not k.startswith("_") and k != "Gagal di"]
    lines += [f"{k:<12}: {v}" for k, v in sysinfo.items()]
    lines.append("Port USB    : " + (", ".join(f"{a} ({USB_VENDORS.get(v, 'VID %04X' % v)})" for a, v in ports)
                                     if ports else "tidak ada port USB serial terdeteksi"))
    log_lines = [l for l in log.splitlines() if l.strip()]
    lines += ["", f"--- {min(tail, len(log_lines))} baris log terakhir ---", *log_lines[-tail:]]
    return "\n".join(lines) + "\n"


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
        self.sysinfo, self.last_ports = {}, []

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
                if quiet:
                    continue
                progress = parse_progress(line)
                if progress:
                    self.ui.progress(progress)  # tidak membanjiri log dengan baris persen
                else:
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
        _, out = self.run([self.cli, "version"], quiet=True, timeout=30)
        cli = re.search(r"Version:\s*(\S+)", out)
        self.sysinfo.update({
            "Sistem": f"{platform.system()} {platform.release()} ({platform.version()}), Python {platform.python_version()}",
            "Alat": f"arduino-cli {cli.group(1) if cli else '?'}, {CORE} {version}"})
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
            self.last_ports = ports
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
                self.ui.fact("Board", report["Board"])
                self.ui.fact("Port", f"{device['port']} ({'USB bawaan' if device['native'] else 'USB serial'})")
                self.ui.fact("MAC", device["mac"])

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
                self.ui.fact("Ukuran program", report.get("Ukuran", "-"))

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
            report["Gagal di"] = f"langkah {step + 1} dari {len(STEPS)}: {STEPS[step]}"
            report["_step"] = step
        report["Durasi"] = f"{time.time() - start:.0f} detik"
        return ok, message, report


# ------------------------------------------------------------------- tampilan


def save_report(text, ok):
    folder = HOME / "laporan"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{datetime.now():%Y-%m-%d_%H-%M-%S}_{'berhasil' if ok else 'gagal'}.txt"
    path.write_text(text, encoding="utf-8")
    return path


def open_path(path):
    if WINDOWS:
        os.startfile(path)
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])


def duration(seconds):
    seconds = int(seconds)
    return f"{seconds // 60}:{seconds % 60:02d}" if seconds < 3600 else f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def eta_text(seconds):
    if seconds < 60:
        return f"± {max(1, int(seconds))} detik lagi"
    if seconds < 3600:
        return f"± {int(seconds // 60) + 1} menit lagi"
    return f"± {int(seconds // 3600)} jam {int(seconds % 3600 // 60)} menit lagi"


class DemoUploader:
    """Simulasi tanpa ESP32 untuk melihat tampilan: --demo (berhasil) atau --demo-gagal."""

    def __init__(self, ui, fail):
        self.ui, self.fail, self.process = ui, fail, None
        self.sysinfo = {"Sistem": "simulasi (--demo)"}
        self.last_ports = [("COM5", 0x1A86)]

    def job(self, ino):
        ui, report = self.ui, {"File": ino}
        ui.step(0, "jalan")
        ui.status("Mengunduh paket board ESP32 (simulasi)...")
        for pct in range(0, 101, 2):
            ui.progress({"kind": "unduh", "name": "esp32:esp-x32@2512", "pct": pct, "done": 3.894 * pct, "total": 389.4})
            time.sleep(0.06)
        ui.log("esp32:esp-x32@2512 downloaded")
        ui.step(0, "ok")
        ui.step(1, "jalan")
        ui.status("Memeriksa COM5 (CH340/CH9102)...")
        time.sleep(1.2)
        if self.fail:
            ui.log("A fatal error occurred: Could not open COM5, the port is busy or doesn't exist.")
            report.update({"Gagal di": f"langkah 2 dari {len(STEPS)}: {STEPS[1]}", "_step": 1})
            ui.step(1, "gagal")
            return False, ("Port sedang dipakai aplikasi lain. Tutup Serial Monitor, Arduino IDE, PuTTY, "
                           "dan sejenisnya."), report
        report.update({"Board": "ESP32, flash 4 MB", "Port": "COM5", "MAC": "a0:b7:65:12:34:56"})
        ui.step(1, "ok", "ESP32 di COM5")
        for key in ("Board", "Port", "MAC"):
            ui.fact(key, report[key])
        ui.step(2, "jalan")
        ui.status("Compile untuk ESP32. Yang pertama bisa beberapa menit...")
        time.sleep(2)
        report["Ukuran"] = "301 KB (23% ruang program)"
        ui.step(2, "ok", report["Ukuran"])
        ui.fact("Ukuran program", report["Ukuran"])
        ui.step(3, "jalan")
        ui.status("Mengirim program ke COM5. Jangan cabut kabel...")
        for pct in range(0, 101, 5):
            ui.progress({"kind": "tulis", "pct": pct})
            time.sleep(0.08)
        ui.step(3, "ok")
        report.update({"Verifikasi": "data di flash cocok",
                       "Setelah upload": "cabut USB, pasang lagi VCC MQ2, baru nyalakan alat"})
        return True, "Upload berhasil. Program sudah berjalan di ESP32.", report


def main():
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, ttk

    demo = next((a for a in sys.argv[1:] if a in ("--demo", "--demo-gagal")), None)
    files = [a for a in sys.argv[1:] if not a.startswith("--")]
    C = {"bg": "#f5f6f8", "card": "#ffffff", "border": "#e3e5e9", "text": "#191919", "text2": "#666666",
         "track": "#eceef1", "tunggu": "#c3c8cf", "jalan": "#257de0", "ok": "#0aac23", "gagal": "#dc3c3d",
         "okbg": "#eef8f0", "failbg": "#fdf0f0", "okink": "#006c10", "failink": "#b3261e"}
    F = "Segoe UI" if WINDOWS else "TkDefaultFont"
    MARKS = {"tunggu": "○", "jalan": "◉", "ok": "✓", "gagal": "✕"}
    WORDS = {"tunggu": "menunggu", "jalan": "berjalan", "ok": "selesai", "gagal": "gagal"}

    def card(parent, **grid):
        frame = tk.Frame(parent, bg=C["card"], highlightthickness=1, highlightbackground=C["border"])
        return frame

    def label(parent, text="", size=10, bold=False, color="text", bg="card", **kw):
        return tk.Label(parent, text=text, font=(F, size, "bold" if bold else "normal"), fg=C[color],
                        bg=C[bg] if bg in C else bg, anchor="w", justify="left", **kw)

    def button(parent, text, command, primary=False):
        b = tk.Button(parent, text=text, command=command, font=(F, 10, "bold" if primary else "normal"),
                      relief="flat", bd=0, padx=14, pady=6, cursor="hand2",
                      bg=C["jalan"] if primary else C["card"], fg="#ffffff" if primary else C["text"],
                      activebackground="#1b64be" if primary else C["track"],
                      activeforeground="#ffffff" if primary else C["text"],
                      highlightthickness=0 if primary else 1, highlightbackground=C["border"])
        return b

    class App:
        def __init__(self, root):
            self.root, self.events = root, queue.Queue()
            self.worker = DemoUploader(self, demo == "--demo-gagal") if demo else Uploader(self)
            self.busy, self.ino, self.report_path, self.claude_text = False, None, None, ""
            self.started, self.step_start, self.step_state, self.rate = None, {}, {}, {}
            root.title("ESP32 Uploader" + (" (simulasi)" if demo else ""))
            height = min(760, root.winfo_screenheight() - 90)
            root.geometry(f"860x{height}+40+10")
            root.minsize(680, min(560, height))
            if root.winfo_screenheight() < 800 and WINDOWS:
                root.state("zoomed")  # layar kecil / zoom besar: pakai layar penuh agar tombol tidak tertutup
            root.configure(bg=C["bg"])
            root.protocol("WM_DELETE_WINDOW", self.close)
            style = ttk.Style(root)
            style.theme_use("clam")
            style.configure("Up.Horizontal.TProgressbar", troughcolor=C["track"], background=C["jalan"],
                            bordercolor=C["track"], lightcolor=C["jalan"], darkcolor=C["jalan"], thickness=10)
            box = tk.Frame(root, bg=C["bg"], padx=20, pady=16)
            box.pack(fill="both", expand=True)
            box.columnconfigure(0, weight=1)

            # judul
            head = tk.Frame(box, bg=C["bg"])
            head.grid(row=0, column=0, sticky="ew", pady=(0, 12))
            label(head, "Upload ke ESP32" + ("  ·  SIMULASI" if demo else ""), 16, True, bg="bg").pack(side="left")
            self.pick_button = button(head, "Pilih file .ino", self.pick)
            self.again_button = button(head, "Ulangi", self.start)
            self.log_button = button(head, "Lihat log", self.toggle_log)
            for b in (self.log_button, self.again_button, self.pick_button):
                b.pack(side="right", padx=(8, 0))
            self.clock = label(head, "", 11, False, "text2", bg="bg")
            self.clock.pack(side="right", padx=(0, 12))
            self.file = label(box, "Belum ada file dipilih", 10, False, "text2", bg="bg")
            self.file.grid(row=1, column=0, sticky="ew", pady=(0, 10))

            # langkah
            steps = tk.Frame(box, bg=C["bg"])
            steps.grid(row=2, column=0, sticky="ew")
            self.cells = []
            for index, name in enumerate(STEPS):
                steps.columnconfigure(index, weight=1, uniform="step")
                cell = card(steps)
                cell.grid(row=0, column=index, sticky="nsew", padx=(0 if index == 0 else 8, 0))
                bar = tk.Frame(cell, height=4, bg=C["tunggu"])
                bar.pack(fill="x")
                title = label(cell, f"○  {index + 1}. {name}", 10, True, padx=12, pady=8)
                title.pack(fill="x")
                detail = label(cell, "menunggu", 9, False, "text2", padx=12, wraplength=170)
                detail.pack(fill="x", pady=(0, 10))
                self.cells.append((bar, title, detail))

            # aktivitas sekarang
            act = card(box)
            act.grid(row=3, column=0, sticky="ew", pady=12)
            inner = tk.Frame(act, bg=C["card"], padx=16, pady=10)
            inner.pack(fill="x")
            inner.columnconfigure(0, weight=1)
            label(inner, "SEDANG DIKERJAKAN", 8, True, "text2").grid(row=0, column=0, sticky="w")
            self.status_label = label(inner, "Pilih file .ino untuk mulai.", 12, True)
            self.status_label.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(2, 8))
            self.bar = ttk.Progressbar(inner, style="Up.Horizontal.TProgressbar", mode="determinate", maximum=100)
            self.bar.grid(row=2, column=0, sticky="ew")
            self.pct = label(inner, "", 12, True)
            self.pct.configure(width=5, anchor="e")
            self.pct.grid(row=2, column=1, sticky="e", padx=(10, 0))
            self.detail = label(inner, "", 9, False, "text2")
            self.detail.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(6, 0))
            inner.bind("<Configure>", lambda e: self.status_label.configure(wraplength=max(e.width - 40, 200)))

            # data board
            facts = card(box)
            facts.grid(row=4, column=0, sticky="ew")
            grid = tk.Frame(facts, bg=C["card"], padx=16, pady=12)
            grid.pack(fill="x")
            self.facts = {}
            for index, key in enumerate(("Board", "Port", "MAC", "Ukuran program")):
                grid.columnconfigure(index, weight=1, uniform="fact")
                label(grid, key.upper(), 8, True, "text2").grid(row=0, column=index, sticky="w")
                self.facts[key] = label(grid, "–", 10, True)
                self.facts[key].grid(row=1, column=index, sticky="w")

            # hasil (muncul setelah selesai)
            self.result = tk.Frame(box, bg=C["okbg"], highlightthickness=1, highlightbackground=C["border"])
            self.result.grid(row=5, column=0, sticky="ew", pady=(12, 0))
            self.result_edge = tk.Frame(self.result, width=5, bg=C["ok"])
            self.result_edge.pack(side="left", fill="y")
            body = tk.Frame(self.result, bg=C["okbg"], padx=16, pady=12)
            body.pack(side="left", fill="both", expand=True)
            self.result_parts = [body]
            self.r_title = label(body, "", 14, True, bg="okbg")
            self.r_sub = label(body, "", 9, True, "text2", bg="okbg")
            self.r_msg = label(body, "", 10, False, bg="okbg")
            self.r_steps = label(body, "", 10, False, bg="okbg")
            for part in (self.r_title, self.r_sub, self.r_msg, self.r_steps):
                part.pack(fill="x", pady=(0, 4))
                self.result_parts.append(part)
            body.bind("<Configure>", lambda e: [w.configure(wraplength=max(e.width - 40, 200))
                                                for w in (self.r_msg, self.r_steps)])
            self.r_buttons = tk.Frame(body, bg=C["okbg"])
            self.r_buttons.pack(fill="x", pady=(6, 0))
            self.result_parts.append(self.r_buttons)
            self.copy_button = button(self.r_buttons, "Salin laporan untuk Claude", self.copy_report, True)
            self.monitor_button = button(self.r_buttons, "Buka dashboard Monitor", self.open_monitor, True)
            self.open_button = button(self.r_buttons, "Buka file laporan", lambda: open_path(self.report_path))
            self.retry_button = button(self.r_buttons, "Ulangi", self.start)
            self.result.grid_remove()

            # log lengkap di jendela terpisah agar jendela utama tetap ringkas
            self.log_window = tk.Toplevel(root)
            self.log_window.title("Log lengkap ESP32 Uploader")
            self.log_window.geometry("820x420")
            self.log_window.protocol("WM_DELETE_WINDOW", self.log_window.withdraw)
            self.log_window.withdraw()
            self.text = scrolledtext.ScrolledText(self.log_window, font=("Consolas", 9), state="disabled",
                                                  wrap="word", relief="flat")
            self.text.pack(fill="both", expand=True)

            self.reset()
            self.refresh()
            root.after(50, self.pump)
            root.after(1000, self.tick)
            root.after(200, self.first)

        # Dipanggil dari thread pekerja: semua lewat antrean ke thread utama.
        def log(self, line):
            self.events.put(lambda: self.write(line))

        def status(self, message):
            self.events.put(lambda: self.show_status(message))

        def progress(self, info):
            self.events.put(lambda: self.show_progress(info))

        def fact(self, key, value):
            self.events.put(lambda: self.facts[key].configure(text=value))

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
            listing = tk.Listbox(window, width=60, height=min(len(options), 10), font=(F, 11))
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

        def tick(self):
            if self.busy and self.started:
                self.clock.configure(text="Waktu berjalan  " + duration(time.time() - self.started))
                for index, state in self.step_state.items():
                    if state == "jalan":
                        self.cells[index][2].configure(text="berjalan · " + duration(time.time() - self.step_start[index]))
            self.root.after(1000, self.tick)

        def write(self, line):
            self.text.configure(state="normal")
            self.text.insert("end", line + "\n")
            self.text.see("end")
            self.text.configure(state="disabled")

        def show_status(self, message):
            self.status_label.configure(text=message)
            self.pct.configure(text="")
            self.detail.configure(text="")
            if self.busy and str(self.bar["mode"]) != "indeterminate":
                self.bar.configure(mode="indeterminate")
                self.bar.start(12)

        def show_progress(self, info):
            if str(self.bar["mode"]) != "determinate":
                self.bar.stop()
                self.bar.configure(mode="determinate")
            self.bar["value"] = info["pct"]
            self.pct.configure(text=f"{info['pct']:.0f}%")
            if info["kind"] == "unduh":
                name, now = info["name"].split(":")[-1].split("@")[0], time.time()
                first = self.rate.get(name)
                if not first or info["done"] < first[1]:
                    self.rate[name] = first = (now, info["done"])
                text = f"Mengunduh {name}  ·  {info['done']:.0f} / {info['total']:.0f} MB"
                speed = (info["done"] - first[1]) / (now - first[0]) if now - first[0] > 3 else 0
                if speed > 0:
                    text += f"  ·  {speed * 1024:.0f} KB/detik  ·  {eta_text((info['total'] - info['done']) / speed)}"
                self.detail.configure(text=text)
            else:
                self.detail.configure(text="Menulis program ke memori ESP32. Jangan cabut kabel.")

        def mark(self, index, state, detail=""):
            bar, title, text = self.cells[index]
            now = time.time()
            if state == "jalan":
                self.step_start[index] = now
            took = duration(now - self.step_start[index]) if state in ("ok", "gagal") and index in self.step_start else ""
            self.step_state[index] = state
            color = C[state]
            bar.configure(bg=color)
            title.configure(text=f"{MARKS[state]}  {index + 1}. {STEPS[index]}", fg=C["text"] if state != "gagal" else C["failink"])
            text.configure(text="  ·  ".join(p for p in (WORDS[state], took, detail) if p))

        def reset(self):
            for index in range(len(STEPS)):
                self.mark(index, "tunggu")
            self.step_start, self.step_state, self.rate = {}, {}, {}
            for value in self.facts.values():
                value.configure(text="–")
            self.text.configure(state="normal")
            self.text.delete("1.0", "end")
            self.text.configure(state="disabled")
            self.result.grid_remove()
            self.bar.stop()
            self.bar.configure(mode="determinate", value=0)
            self.pct.configure(text="")
            self.detail.configure(text="")

        def refresh(self):
            self.pick_button.configure(state="disabled" if self.busy else "normal")
            self.again_button.configure(state="normal" if self.ino and not self.busy else "disabled")

        def toggle_log(self):
            self.log_window.deiconify()
            self.log_window.lift()

        def first(self):
            if demo:
                self.ino = str(Path(__file__).with_name("MonitorGas") / "MonitorGas.ino")
                self.start()
            elif files and Path(files[0]).is_file():
                self.ino = str(Path(files[0]).resolve())  # file diseret ke ikon
                self.start()
            else:
                self.pick()

        def pick(self):
            path = filedialog.askopenfilename(parent=self.root, title="Pilih program Arduino (.ino)",
                                              filetypes=[("Program Arduino", "*.ino"), ("Semua file", "*.*")])
            if not path:
                self.status_label.configure(text="Pilih file .ino untuk mulai.")
                return
            self.ino = path
            self.start()

        def start(self):
            self.reset()
            self.file.configure(text="File:  " + str(self.ino))
            if Path(self.ino).suffix.lower() != ".ino":
                self.status_label.configure(text="File harus berakhiran .ino. Pilih MonitorGas\\MonitorGas.ino.")
                self.ino = None
                self.refresh()
                return
            self.busy, self.started = True, time.time()
            self.refresh()
            self.show_status("Memulai...")
            threading.Thread(target=self.background, daemon=True).start()

        def background(self):
            try:
                result = self.worker.job(self.ino)
            except Exception as err:  # jaga-jaga: jendela tidak boleh diam tanpa laporan
                result = (False, f"Kesalahan tak terduga: {type(err).__name__}: {err}", {"File": self.ino})
            self.events.put(lambda: self.finish(*result))

        def finish(self, ok, message, report):
            self.busy = False
            self.bar.stop()
            self.bar.configure(mode="determinate", value=100 if ok else self.bar["value"])
            self.clock.configure(text="Total waktu  " + duration(time.time() - self.started))
            log = self.text.get("1.0", "end")
            args = (ok, message, report, self.worker.sysinfo, self.worker.last_ports, log)
            self.claude_text = build_report(*args, tail=60)
            try:
                self.report_path = save_report(build_report(*args, tail=100000), ok)
            except OSError as err:
                self.report_path = None
                self.write(f"Laporan tidak bisa disimpan: {err}")
            self.show_result(ok, message, report)
            self.refresh()
            self.root.bell()

        def show_result(self, ok, message, report):
            bg = C["okbg"] if ok else C["failbg"]
            for widget in [self.result, *self.result_parts]:
                widget.configure(bg=bg)
            self.result_edge.configure(bg=C["ok"] if ok else C["gagal"])
            for b in (self.copy_button, self.monitor_button, self.open_button, self.retry_button):
                b.pack_forget()
            if ok:
                self.status_label.configure(text="Selesai.")
                self.pct.configure(text="100%")
                self.detail.configure(text="")
                self.r_title.configure(text="✓  Upload berhasil", fg=C["okink"])
                self.r_sub.configure(text=f"Verifikasi: {report.get('Verifikasi', '-')}")
                self.r_msg.configure(text=message)
                todo = []
                if report.get("Setelah upload"):
                    todo.append("Cabut USB, pasang lagi kabel VCC MQ2, lalu colokkan USB lagi.")
                todo.append("Klik 'Buka dashboard Monitor', lalu klik Hubungkan ESP32.")
                self.monitor_button.pack(side="left", padx=(0, 8))
            else:
                code, title, todo = classify_failure(message)
                self.status_label.configure(text="Berhenti karena ada masalah.")
                self.detail.configure(text="")
                self.r_title.configure(text=f"✕  Upload gagal: {title}", fg=C["failink"])
                self.r_sub.configure(text=f"KODE: {code}   ·   Gagal di {report.get('Gagal di', '-')}")
                self.r_msg.configure(text=message)
                self.copy_button.configure(text="Salin laporan untuk Claude")
                self.copy_button.pack(side="left", padx=(0, 8))
            self.r_steps.configure(text="Yang perlu dilakukan:\n" + "\n".join(f"  {i}. {t}" for i, t in enumerate(todo, 1)))
            if self.report_path:
                self.open_button.pack(side="left", padx=(0, 8))
            if not ok:
                self.retry_button.pack(side="left", padx=(0, 8))
            self.result.grid()

        def copy_report(self):
            self.root.clipboard_clear()
            self.root.clipboard_append(self.claude_text)
            self.root.update()
            self.copy_button.configure(text="✓ Tersalin. Tempel (Ctrl+V) ke chat Claude")
            self.root.after(4000, lambda: self.copy_button.configure(text="Salin laporan untuk Claude"))

        def open_monitor(self):
            launcher = Path(__file__).with_name("MONITOR-ESP32.bat")
            page = Path(__file__).with_name("dashboard") / "index.html"
            open_path(launcher if launcher.is_file() else page)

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
