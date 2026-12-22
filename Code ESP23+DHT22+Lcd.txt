#include <WiFi.h>
#include <Preferences.h>
#include <Wire.h>
#include <LiquidCrystal_I2C.h>
#include <DHT.h>
#include <math.h>

// ================== KONFIGURASI ==================
#define DHT_PIN     4
#define DHT_TYPE    DHT22
#define MQ2_PIN     34
#define BUTTON_PIN  0
#define LCD_ADDR    0x27     // ganti 0x3F jika LCD tidak tampil

const float VC              = 5.0;   // tegangan pin 5V (ukur dengan multimeter)
const float RL_MODULE       = 1.0;   // kOhm, resistor beban modul MQ2 ("102" = 1k)
const float R_DIVIDER_TOTAL = 30.0;  // kOhm (10k + 20k)
const float DIVIDER_RATIO   = 1.5;   // (10k+20k)/20k
const float CLEAN_AIR_RATIO = 9.83;  // Rs/R0 udara bersih (datasheet MQ2)

const float RATIO_WASPADA = 5.0;
const float RATIO_BAHAYA  = 2.0;

// Estimasi CH4 (perkiraan dari kurva datasheet MQ2)
const float CH4_A = 3834.0;
const float CH4_B = -2.688;

const unsigned long READ_INTERVAL = 2000;
const unsigned long MQ2_WARMUP    = 60000;
const int CAL_SAMPLES = 50;

// --- Deteksi kestabilan CH4 ---
const int   STAB_N       = 30;       // 30 sampel x 2 detik = jendela 60 detik
const float STAB_REL     = 0.10;     // variasi maksimum 10% dari rata-rata
const float STAB_ABS     = 1.0;      // atau maksimum 1 ppm (untuk nilai yang sangat kecil)
const unsigned long STAB_TIMEOUT = 20UL * 60000;   // maksimal 20 menit sejak alat menyala
// =================================================

DHT dht(DHT_PIN, DHT_TYPE);
LiquidCrystal_I2C lcd(LCD_ADDR, 16, 2);
Preferences prefs;

float r0 = 0;
bool pendingCal = false;

float stabBuf[STAB_N];
int   stabCount = 0, stabIdx = 0;
bool  siap = false;                 // true = data sudah stabil & ditampilkan
float variasiPersen = NAN;
unsigned long tTungguMulai = 0;     // kapan mulai menunggu stabil

float RL_EFF = RL_MODULE;
float suhu = NAN, kelembapan = NAN;
float gasVolt = 0, rs = NAN, ratio = NAN;
float ppmCH4 = NAN, ppmLPG = NAN;
String gasStatus = "-";

unsigned long tRead = 0, tStart = 0;

void tampilLCD();
void resetStabil();

// ---------- Utilitas ----------
void lcdLine(uint8_t row, String text) {
  while (text.length() < 16) text += ' ';
  lcd.setCursor(0, row);
  lcd.print(text.substring(0, 16));
}

String f1(float v) { return isnan(v) ? String("--.-") : String(v, 1); }

// ---------- Simpan / muat R0 ----------
void loadR0() {
  prefs.begin("config", true);
  r0 = prefs.getFloat("r0", 0);
  prefs.end();
}

void saveR0() {
  prefs.begin("config", false);
  prefs.putFloat("r0", r0);
  prefs.end();
}

// ---------- MQ2 ----------
float bacaTeganganMQ2() {
  long sumMv = 0;
  for (int i = 0; i < 10; i++) {
    sumMv += analogReadMilliVolts(MQ2_PIN);
    delay(5);
  }
  return (sumMv / 10.0) / 1000.0 * DIVIDER_RATIO;
}

float hitungRs(float v) {
  if (v < 0.01) v = 0.01;
  if (v > VC - 0.01) v = VC - 0.01;
  return RL_EFF * (VC - v) / v;
}

void kalibrasiR0() {
  Serial.println("Kalibrasi R0 dimulai (pastikan udara bersih)...");
  lcdLine(0, "Kalibrasi R0...");
  float sumRs = 0;
  for (int i = 0; i < CAL_SAMPLES; i++) {
    sumRs += hitungRs(bacaTeganganMQ2());
    lcdLine(1, "Udara bersih " + String((i + 1) * 100 / CAL_SAMPLES) + "%");
    delay(200);
  }
  r0 = (sumRs / CAL_SAMPLES) / CLEAN_AIR_RATIO;
  saveR0();
  Serial.printf("R0 = %.3f kOhm (disimpan)\n", r0);
  lcdLine(0, "Kalibrasi selesai");
  lcdLine(1, "R0=" + String(r0, 2) + " kOhm");
  delay(2500);
  resetStabil();   // skala CH4 berubah -> tunggu stabil lagi
}

// ---------- Kestabilan CH4 ----------
void resetStabil() {
  stabCount = 0;
  stabIdx = 0;
  siap = false;
  variasiPersen = NAN;
  tTungguMulai = millis();
}

void tampilPesan(String a, String b, unsigned long ms) {
  lcdLine(0, a);
  lcdLine(1, b);
  delay(ms);
}

void cekStabil() {
  if (siap) return;
  if (millis() - tStart < MQ2_WARMUP) return;          // masih pemanasan minimal
  if (r0 <= 0 || isnan(ppmCH4)) return;                 // belum kalibrasi

  if (tTungguMulai == 0) tTungguMulai = millis();

  stabBuf[stabIdx] = ppmCH4;
  stabIdx = (stabIdx + 1) % STAB_N;
  if (stabCount < STAB_N) stabCount++;
  if (stabCount < STAB_N) return;                       // jendela 60 detik belum penuh

  float mn = stabBuf[0], mx = stabBuf[0], sum = 0;
  for (int i = 0; i < STAB_N; i++) {
    float v = stabBuf[i];
    if (v < mn) mn = v;
    if (v > mx) mx = v;
    sum += v;
  }
  float rata = sum / STAB_N;
  float rentang = mx - mn;
  variasiPersen = rata > 0 ? rentang / rata * 100.0 : NAN;
  float batas = max(STAB_REL * rata, STAB_ABS);

  Serial.printf("Cek stabil: CH4 rata %.1f ppm, rentang %.2f ppm (%.1f%%), batas %.2f ppm\n",
                rata, rentang, variasiPersen, batas);

  if (rentang <= batas) {
    siap = true;
    Serial.println(">>> CH4 STABIL. Silakan ambil data.");
    tampilPesan("Data sudah stabil", "Silakan ambil", 1500);
    tampilPesan("Silakan ambil", "data", 1500);
  } else if (millis() - tTungguMulai >= STAB_TIMEOUT) {
    siap = true;
    Serial.println(">>> Batas waktu tercapai, CH4 belum stabil. Data tetap ditampilkan.");
    tampilPesan("CH4 belum stabil", "20 mnt terlewati", 2000);
    tampilPesan("Data ditampilkan", "(hati-hati)", 1500);
  }
}

// ---------- Tombol BOOT ----------
void cekTombol() {
  if (digitalRead(BUTTON_PIN) != LOW) return;
  unsigned long t0 = millis();
  bool kal = false;
  while (digitalRead(BUTTON_PIN) == LOW) {
    unsigned long d = millis() - t0;
    if (d >= 8000 && !kal) {
      kal = true;
      lcdLine(0, "Lepas tombol utk");
      lcdLine(1, "KALIBRASI R0");
    } else if (d >= 1000 && !kal) {
      lcdLine(0, "Tahan 8 detik");
      lcdLine(1, "utk kalibrasi R0");
    }
    delay(50);
  }
  if (kal) {
    if (millis() - tStart < MQ2_WARMUP) {
      pendingCal = true;
      lcdLine(0, "Kalibrasi stlh");
      lcdLine(1, "pemanasan MQ2");
      delay(2000);
    } else {
      kalibrasiR0();
    }
  }
  tampilLCD();
}

// ---------- Baca sensor ----------
void bacaSensor() {
  float h = dht.readHumidity();
  float t = dht.readTemperature();
  if (!isnan(h) && !isnan(t)) {
    kelembapan = h;
    suhu = t;
  } else {
    Serial.println("Gagal baca DHT22");
  }

  gasVolt = bacaTeganganMQ2();
  rs = hitungRs(gasVolt);
  if (r0 > 0) {
    ratio  = rs / r0;
    ppmCH4 = CH4_A * pow(ratio, CH4_B);
    ppmLPG = 574.25 * pow(ratio, -2.222);
  } else {
    ratio = ppmCH4 = ppmLPG = NAN;
  }

  bool panas = millis() - tStart < MQ2_WARMUP;
  if (panas)                      gasStatus = "PANAS";
  else if (r0 <= 0)               gasStatus = "KALIB";
  else if (ratio < RATIO_BAHAYA)  gasStatus = "BAHAYA";
  else if (ratio < RATIO_WASPADA) gasStatus = "WASPADA";
  else                            gasStatus = "AMAN";

  Serial.printf("T:%.1fC RH:%.1f%% | V:%.2f Rs/R0:%.2f | CH4:%.0f LPG:%.0f ppm | %s\n",
                suhu, kelembapan, gasVolt, ratio, ppmCH4, ppmLPG, gasStatus.c_str());
}

// ---------- LCD ----------
void tampilLCD() {
  unsigned long jalan = millis() - tStart;

  // Tahap 1: pemanasan minimal
  if (jalan < MQ2_WARMUP) {
    lcdLine(0, "Pemanasan sensor");
    lcdLine(1, "Tunggu " + String((MQ2_WARMUP - jalan) / 1000 + 1) + " detik");
    return;
  }

  // Tahap 2: menunggu CH4 stabil
  if (!siap) {
    lcdLine(0, "Menunggu stabil");
    if (r0 <= 0 || isnan(ppmCH4)) {
      lcdLine(1, "Kalibrasi R0...");
    } else if (stabCount < STAB_N) {
      lcdLine(1, "CH4:" + String((long)(ppmCH4 + 0.5)) + " cek " + String(stabCount * 100 / STAB_N) + "%");
    } else {
      lcdLine(1, "CH4:" + String((long)(ppmCH4 + 0.5)) + " var" + String(variasiPersen, 0) + "%");
    }
    return;
  }

  // Tahap 3: data siap diambil
  lcdLine(0, "T:" + f1(suhu) + "C RH:" + f1(kelembapan) + "%");
  if (r0 <= 0 || isnan(ppmCH4)) lcdLine(1, "CH4: -- ppm");
  else                          lcdLine(1, "CH4: " + String((long)(ppmCH4 + 0.5)) + " ppm");
}

// =================================================
void setup() {
  Serial.begin(115200);
  pinMode(BUTTON_PIN, INPUT_PULLUP);
  analogReadResolution(12);
  WiFi.mode(WIFI_OFF);   // tanpa IoT: WiFi dimatikan (hemat daya)

  if (R_DIVIDER_TOTAL > 0) RL_EFF = RL_MODULE * R_DIVIDER_TOTAL / (RL_MODULE + R_DIVIDER_TOTAL);

  Wire.begin(21, 22);
  lcd.init();
  lcd.backlight();
  lcdLine(0, "Monitor Offline");
  lcdLine(1, "MQ2 + DHT22");
  delay(1500);

  dht.begin();
  loadR0();
  Serial.printf("R0 tersimpan: %.3f kOhm\n", r0);
  if (r0 <= 0) pendingCal = true;

  tStart = millis();
  resetStabil();
  tTungguMulai = tStart;   // batas 20 menit dihitung sejak alat menyala
}

void loop() {
  unsigned long now = millis();

  cekTombol();

  if (pendingCal && now - tStart >= MQ2_WARMUP) {
    pendingCal = false;
    kalibrasiR0();
  }

  if (now - tRead >= READ_INTERVAL) {
    tRead = now;
    bacaSensor();
    cekStabil();
    tampilLCD();
  }

}