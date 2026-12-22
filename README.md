# Upload Program ke ESP32 + Dashboard Monitor Gas

Upload program ke ESP32 tanpa Arduino IDE, lalu pantau sensor MQ2 + DHT22 lewat dashboard di browser.

## Isi

| File | Fungsi |
|---|---|
| `UPLOAD-ESP32.bat` | Upload program sekali klik (deteksi port, compile, upload otomatis) |
| `MonitorGas/MonitorGas.ino` | Program monitor gas MQ2 + DHT22 + LCD I2C |
| `MONITOR-ESP32.bat` | Membuka dashboard monitoring (Edge/Chrome) |
| `dashboard/index.html` | Dashboard realtime lewat kabel USB (Web Serial) |

## Cara pakai

1. **Download:** klik **Code → Download ZIP**, lalu **extract** (jangan dijalankan dari dalam ZIP).
2. **Siapkan ESP32:** lepas kabel **VCC MQ2**, lalu colokkan ESP32 ke laptop dengan kabel USB *data*.
3. **Upload:** klik dua kali `UPLOAD-ESP32.bat`, pilih `MonitorGas\MonitorGas.ino`, tunggu sampai **"Upload berhasil"**, lalu tutup jendelanya.
   - Pertama kali dipakai, alat ini mengunduh `arduino-cli` dan paket board ESP32 (besar). Kalau Arduino IDE dengan paket ESP32 sudah terpasang, paket itu yang dipakai.
   - Macet di "tidak masuk mode upload"? Tahan tombol **BOOT**, klik **Ulangi**, lepas saat upload berjalan.
4. **Nyalakan alat:** cabut USB, pasang lagi VCC MQ2, colok USB lagi.
5. **Pantau:** klik dua kali `MONITOR-ESP32.bat`, klik **Hubungkan ESP32**, pilih port CH340/CP210x/USB Serial.

> Port USB hanya bisa dipakai satu aplikasi. Klik **Putuskan** di dashboard sebelum upload ulang.

## Kalau upload gagal

Jendela uploader menampilkan kotak merah berisi **KODE** masalah (misalnya `USB-TIDAK-TERBACA`, `PORT-SIBUK`,
`MODE-UPLOAD`), di langkah mana gagalnya, dan langkah perbaikan bernomor.

- Klik **Salin laporan untuk Claude**, lalu tempel (Ctrl+V) ke chat. Laporan berisi kode, pesan, versi alat,
  daftar port USB, dan 60 baris log terakhir.
- Laporan lengkap juga tersimpan di folder `ESP32-Uploader\laporan` di folder pengguna.
- Ingin melihat tampilan tanpa ESP32? Jalankan `py esp32_uploader.py --demo` atau `--demo-gagal`.

## Kalau ESP32 tidak terdeteksi

Urutan cek: **kabel** (harus kabel data, bukan kabel charge saja), lalu **driver** CH340/CP210x di Device Manager, baru **board**-nya.
