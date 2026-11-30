/*
 * CaspianGuard AI — прошивка ESP32 (ESP32-WROOM-32 DevKit)
 * ----------------------------------------------------------
 * Raspberry Pi ("мозг") по USB-кабелю говорит ESP32, что делать; ESP32 крутит моторы через
 * два драйвера BTS7960, включает конвейер и подводный свет, читает GPS и датчики и следит за безопасностью.
 *
 * Протокол (одна строка = одна команда, конец строки '\n', USB Serial 115200):
 *   Pi -> ESP32:
 *     M,<лев>,<прав>   моторы, мощность -100..100 (минус = назад)     пример: M,60,-40
 *     C,1 / C,0        конвейер вкл / выкл
 *     L,<0..100>       яркость подводного света, %                     пример: L,70
 *     S                стоп: моторы 0 сразу, конвейер выкл (свет не трогаем)
 *     ?                диагностика: "сырые" значения датчиков (для калибровки)
 *   ESP32 -> Pi:
 *     T,<lat>,<lon>,<leak>,<temp>,<ph>,<vbat>   раз в секунду. Нет значения = nan
 *     LEAK             протечка! (сразу и потом каждую секунду)   — моторы стоп до перезагрузки ESP32
 *     LOWBAT           аккумулятор ниже VBAT_LOW (каждую секунду) — всё стоп до перезагрузки ESP32
 *     # ...            строки для человека (Pi их пропускает)
 *
 * БЕЗОПАСНОСТЬ:
 *   - нет команд дольше 1 с -> моторы и конвейер стоп (failsafe);
 *   - протечка -> моторы и конвейер стоп, драйверы выключены (EN = LOW);
 *   - аккумулятор < 11,4 В дольше 3 с -> всё стоп, мигает светодиод на плате.
 *
 * Только встроенные возможности пакета плат ESP32 — НИЧЕГО доустанавливать не нужно
 * (DS18B20 читается своим маленьким кодом, без библиотек OneWire/DallasTemperature).
 *
 * Сборка и прошивка (подробно — firmware/esp32/README.md):
 *   PlatformIO:  cd firmware/esp32 && pio run -t upload && pio device monitor
 *   Arduino IDE: открыть этот файл, плата "ESP32 Dev Module", монитор порта 115200.
 */

#include <Arduino.h>
#include "driver/gpio.h"

// =====================================================================
//  НАСТРОЙКИ — меняй здесь
// =====================================================================

// ---- Моторы гребных колёс ----
// Поворот делается разной скоростью колёс (её считает Raspberry Pi), ESP32 плавно доводит каждое колесо до цели.
const bool INVERT_LEFT  = false;   // колесо крутится не в ту сторону? поменяй на true
const bool INVERT_RIGHT = false;
const int  MAX_POWER    = 100;     // ограничение мощности, %. Для первых испытаний поставь 50!
const int  RAMP_STEP    = 2;       // плавность: на сколько % меняется мощность каждые 20 мс (0->100% за 1 с)
// Медленные моторы с редуктором не трогаются при малом ШИМ (гудят и стоят). Любая ненулевая команда
// растягивается на диапазон MIN_DUTY..100%. Подбери: при команде M,5,5 колёса должны еле-еле крутиться.
const int  MIN_DUTY     = 25;      // %, 0 = отключить
const int  DEADBAND     = 3;       // команды |p| < 3% считаем нулём
const unsigned long FAILSAFE_MS = 1000;

// ---- Конвейер и свет ----
const int CONVEYOR_POWER = 80;     // мощность конвейера при C,1, %
const int CONVEYOR_STEP  = 5;      // плавный пуск конвейера (% за 20 мс)

// ---- Датчик протечки ----
const bool LEAK_ENABLED   = true;  // датчик ещё не подключён? поставь false, иначе "висящий" пин даст ложную протечку
const int  LEAK_THRESHOLD = 1500;  // 0..4095: выше — вода. Сухой датчик даёт ~0, мокрый — 1500..4000
const unsigned long LEAK_PERIOD_MS = 2000;  // как часто мерить (питание включается только на время замера)
const unsigned long LEAK_SETTLE_MS = 10;

// ---- Температура воды DS18B20 ----
const bool TEMP_ENABLED = true;

// ---- pH (по желанию) ----
const bool  PH_ENABLED = false;    // подключил модуль pH — поставь true и откалибруй (см. README)
const float PH_DIVIDER = 1.5;      // делитель 10к (сверху) / 20к (снизу): (10+20)/20
const float PH_V7 = 2.50;          // напряжение модуля в буферном растворе pH 7 (команда ? покажет "ph_v")
const float PH_V4 = 3.05;          // напряжение модуля в буферном растворе pH 4

// ---- Аккумулятор ----
const float VBAT_DIVIDER = 5.7;    // делитель 47к (сверху) / 10к (снизу): (47+10)/10
const float VBAT_CAL     = 1.00;   // поправка: (вольтметр) / (что показывает ESP32)
const float VBAT_LOW     = 11.4;   // ниже — стоп
const unsigned long VBAT_LOW_MS = 3000;     // столько времени подряд (просадки при разгоне не считаются)
const float VBAT_PRESENT = 3.0;    // меньше — делитель не подключён (питаемся от USB) — проверку не делаем

// ---- Пины (по схеме команды) ----
const int PIN_L_RPWM = 25, PIN_L_LPWM = 26, PIN_L_EN = 27;   // левый BTS7960 (EN = R_EN + L_EN вместе)
const int PIN_R_RPWM = 18, PIN_R_LPWM = 19, PIN_R_EN = 23;   // правый BTS7960
const int PIN_CONVEYOR = 13;       // MOSFET конвейера (ШИМ)
const int PIN_LIGHT    = 4;        // MOSFET подводного света (ШИМ)
const int PIN_GPS_RX   = 16;       // RX2 ESP32 <- TX модуля NEO-6M
const int PIN_GPS_TX   = 17;       // TX2 ESP32 -> RX модуля
const int PIN_LEAK     = 34;       // датчик протечки S (только вход)
const int PIN_LEAK_PWR = 22;       // питание датчика протечки
const int PIN_DS18B20  = 33;       // DS18B20 DATA (резистор 4,7 кОм к 3,3 В!)
const int PIN_PH       = 35;       // pH через делитель (только вход)
const int PIN_VBAT     = 36;       // напряжение АКБ через делитель (VP, только вход)
const int PIN_LED      = 2;        // встроенный светодиод

const unsigned long TELEMETRY_MS   = 1000;
const unsigned long GPS_TIMEOUT_MS = 5000;  // GPS молчит дольше — координаты = nan

// =====================================================================
//  Дальше обычно ничего менять не нужно
// =====================================================================

// ---------- ШИМ (совместимо с пакетом плат ESP32 2.x, 3.x и новее) ----------
const int PWM_MOTOR_FREQ = 20000;  // 20 кГц: BTS7960 тянет до 25 кГц, моторы не пищат
const int PWM_AUX_FREQ   = 1000;   // 1 кГц для MOSFET конвейера и света (меньше нагрев MOSFET)
const int PWM_BITS       = 10;
const int PWM_MAX        = (1 << PWM_BITS) - 1;

void pwmSetup(int pin, int channel, int freq) {
#if ESP_ARDUINO_VERSION_MAJOR >= 3
  (void)channel;
  ledcAttach(pin, freq, PWM_BITS);
#else
  ledcSetup(channel, freq, PWM_BITS);
  ledcAttachPin(pin, channel);
#endif
}

void pwmWrite(int pin, int channel, int percent) {
  uint32_t duty = (uint32_t)constrain(percent, 0, 100) * PWM_MAX / 100;
#if ESP_ARDUINO_VERSION_MAJOR >= 3
  (void)channel;
  ledcWrite(pin, duty);
#else
  (void)pin;
  ledcWrite(channel, duty);
#endif
}

// каналы для пакета плат 2.x (пары каналов делят таймер: 0-3 = 20 кГц, 4-5 = 1 кГц)
enum { CH_L_R = 0, CH_L_L = 1, CH_R_R = 2, CH_R_L = 3, CH_CONV = 4, CH_LIGHT = 5 };

// ---------- состояние ----------
int targetL = 0, targetR = 0, outL = 0, outR = 0;
bool conveyorOn = false;
int conveyorOut = 0, lightPct = 0;
bool failsafe = true, leakLatched = false, lowBatLatched = false;
unsigned long lastCmdMs = 0, lastRampMs = 0, lastTelemetryMs = 0, lastLedMs = 0;
bool ledState = false;
String serialBuf;

// ---------- моторы (BTS7960: RPWM = вперёд, LPWM = назад) ----------
// мощность 0..100 -> скважность ШИМ с учётом "мёртвой зоны" медленного мотора
int powerToDuty(int a) {
  if (a < DEADBAND) return 0;
  return MIN_DUTY + (long)(100 - MIN_DUTY) * a / 100;
}

void motorWrite(int side, int p) {   // side 0 = левый, 1 = правый; p = -100..100
  int rp = side == 0 ? PIN_L_RPWM : PIN_R_RPWM, lp = side == 0 ? PIN_L_LPWM : PIN_R_LPWM;
  int rc = side == 0 ? CH_L_R : CH_R_R,          lc = side == 0 ? CH_L_L : CH_R_L;
  int duty = powerToDuty(abs(p));
  // никогда не подаём ШИМ на оба входа сразу
  pwmWrite(rp, rc, p > 0 ? duty : 0);
  pwmWrite(lp, lc, p < 0 ? duty : 0);
}

void applyMotors() {
  motorWrite(0, INVERT_LEFT ? -outL : outL);
  motorWrite(1, INVERT_RIGHT ? -outR : outR);
}

void driversEnable(bool on) {
  digitalWrite(PIN_L_EN, on ? HIGH : LOW);
  digitalWrite(PIN_R_EN, on ? HIGH : LOW);
}

// шаг к цели; при смене направления сначала останавливаемся в нуле (бережём мотор и драйвер)
int stepTowards(int cur, int target, int step) {
  if (cur > 0 && target < 0) return max(cur - step, 0);
  if (cur < 0 && target > 0) return min(cur + step, 0);
  if (target > cur) return min(cur + step, target);
  if (target < cur) return max(cur - step, target);
  return cur;
}

bool halted() { return leakLatched || lowBatLatched; }

void stopMotorsNow() {
  targetL = targetR = outL = outR = 0;
  applyMotors();
}

// ---------- GPS NEO-6M (NMEA, строка RMC) ----------
double gpsLat = NAN, gpsLon = NAN;
unsigned long gpsFixMs = 0;
char nmeaBuf[100];
int nmeaLen = 0;
unsigned long nmeaLines = 0;

bool nmeaChecksumOk(const char* s) {
  const char* star = strchr(s, '*');
  if (s[0] != '$' || !star || strlen(star) < 3) return false;
  uint8_t c = 0;
  for (const char* p = s + 1; p < star; p++) c ^= (uint8_t)*p;
  char hex[3] = {star[1], star[2], 0};
  return (uint8_t)strtol(hex, NULL, 16) == c;
}

double nmeaCoord(const char* v, char hemi) {   // "4338.760","N" -> 43.6460
  if (!v[0] || !hemi) return NAN;
  double x = atof(v);
  int deg = (int)(x / 100);
  double res = deg + (x - deg * 100) / 60.0;
  return (hemi == 'S' || hemi == 'W') ? -res : res;
}

void handleNmea(char* line) {
  if (!nmeaChecksumOk(line)) return;
  nmeaLines++;
  if (strlen(line) < 6 || strncmp(line + 3, "RMC", 3) != 0) return;   // $GPRMC / $GNRMC
  char* f[14];
  int n = 0;
  f[n++] = line;
  for (char* p = line; *p && n < 14; p++) {
    if (*p == ',') { *p = 0; f[n++] = p + 1; }
    else if (*p == '*') { *p = 0; break; }
  }
  if (n < 7 || f[2][0] != 'A') return;   // 'A' = координаты есть, 'V' = спутники ещё не найдены
  double lat = nmeaCoord(f[3], f[4][0]), lon = nmeaCoord(f[5], f[6][0]);
  if (isnan(lat) || isnan(lon)) return;
  gpsLat = lat;
  gpsLon = lon;
  gpsFixMs = millis();
}

void gpsPoll() {
  while (Serial2.available()) {
    char c = (char)Serial2.read();
    if (c == '\n') {
      nmeaBuf[nmeaLen] = 0;
      if (nmeaLen && nmeaBuf[nmeaLen - 1] == '\r') nmeaBuf[nmeaLen - 1] = 0;
      handleNmea(nmeaBuf);
      nmeaLen = 0;
    } else if (nmeaLen < (int)sizeof(nmeaBuf) - 1) {
      nmeaBuf[nmeaLen++] = c;
    } else {
      nmeaLen = 0;   // слишком длинная строка — мусор
    }
  }
}

bool gpsHasFix() { return gpsFixMs != 0 && millis() - gpsFixMs < GPS_TIMEOUT_MS; }

// ---------- DS18B20: свой маленький 1-Wire (без библиотек) ----------
// Пин работает как "открытый сток": 0 — тянем линию вниз, 1 — отпускаем (наверх тянет резистор 4,7 кОм).
portMUX_TYPE owMux = portMUX_INITIALIZER_UNLOCKED;
const gpio_num_t OW = (gpio_num_t)PIN_DS18B20;

bool owReset() {
  gpio_set_level(OW, 0);
  delayMicroseconds(480);
  portENTER_CRITICAL(&owMux);
  gpio_set_level(OW, 1);
  delayMicroseconds(70);
  bool present = gpio_get_level(OW) == 0;   // датчик отвечает импульсом присутствия
  portEXIT_CRITICAL(&owMux);
  delayMicroseconds(410);
  return present;
}

void owWriteBit(bool b) {
  portENTER_CRITICAL(&owMux);
  gpio_set_level(OW, 0);
  if (b) { delayMicroseconds(6);  gpio_set_level(OW, 1); delayMicroseconds(64); }
  else   { delayMicroseconds(60); gpio_set_level(OW, 1); delayMicroseconds(10); }
  portEXIT_CRITICAL(&owMux);
}

bool owReadBit() {
  portENTER_CRITICAL(&owMux);
  gpio_set_level(OW, 0);
  delayMicroseconds(3);
  gpio_set_level(OW, 1);
  delayMicroseconds(10);
  bool b = gpio_get_level(OW);
  portEXIT_CRITICAL(&owMux);
  delayMicroseconds(53);
  return b;
}

void owWriteByte(uint8_t v) { for (int i = 0; i < 8; i++) owWriteBit((v >> i) & 1); }
uint8_t owReadByte() { uint8_t v = 0; for (int i = 0; i < 8; i++) if (owReadBit()) v |= (1 << i); return v; }

uint8_t owCrc8(const uint8_t* d, int n) {   // CRC8 Dallas/Maxim
  uint8_t crc = 0;
  for (int i = 0; i < n; i++) {
    uint8_t b = d[i];
    for (int j = 0; j < 8; j++) {
      uint8_t mix = (crc ^ b) & 1;
      crc >>= 1;
      if (mix) crc ^= 0x8C;
      b >>= 1;
    }
  }
  return crc;
}

float waterTemp = NAN;
bool tempConverting = false, tempFirst = true;
unsigned long tempT0 = 0, tempLastMs = 0;

void tempPoll(unsigned long now) {
  if (!TEMP_ENABLED) return;
  if (!tempConverting && now - tempLastMs >= 2000) {
    tempLastMs = now;
    if (owReset()) {
      owWriteByte(0xCC);   // Skip ROM (датчик на линии один)
      owWriteByte(0x44);   // Convert T: замер длится до 750 мс — не ждём, идём дальше
      tempConverting = true;
      tempT0 = now;
    } else {
      waterTemp = NAN;     // датчик не ответил (не подключён / нет резистора 4,7 кОм)
    }
  }
  if (tempConverting && now - tempT0 >= 800) {
    tempConverting = false;
    uint8_t d[9];
    if (!owReset()) { waterTemp = NAN; return; }
    owWriteByte(0xCC);
    owWriteByte(0xBE);     // Read Scratchpad
    for (int i = 0; i < 9; i++) d[i] = owReadByte();
    if (owCrc8(d, 8) != d[8]) { waterTemp = NAN; return; }
    float t = (int16_t)((d[1] << 8) | d[0]) / 16.0f;
    if (tempFirst && t == 85.0f) { tempFirst = false; return; }   // 85 °C = значение при включении, не замер
    tempFirst = false;
    waterTemp = t;
  }
}

// ---------- датчик протечки (питание только на время замера) ----------
bool leakMeasuring = false;
unsigned long leakT0 = 0, leakLastMs = 0;
int leakRaw = -1;

void triggerLeak() {
  if (leakLatched) return;
  leakLatched = true;
  conveyorOn = false;
  conveyorOut = 0;
  pwmWrite(PIN_CONVEYOR, CH_CONV, 0);
  stopMotorsNow();
  driversEnable(false);
  Serial.println("LEAK");
  Serial.println("# ПРОТЕЧКА! Моторы остановлены до перезагрузки ESP32");
}

void leakPoll(unsigned long now) {
  if (!LEAK_ENABLED) return;
  if (!leakMeasuring && now - leakLastMs >= LEAK_PERIOD_MS) {
    leakLastMs = now;
    digitalWrite(PIN_LEAK_PWR, HIGH);
    leakMeasuring = true;
    leakT0 = now;
  }
  if (leakMeasuring && now - leakT0 >= LEAK_SETTLE_MS) {
    leakRaw = analogRead(PIN_LEAK);
    digitalWrite(PIN_LEAK_PWR, LOW);   // сразу выключаем: под напряжением солёная вода разъедает дорожки
    leakMeasuring = false;
    if (leakRaw > LEAK_THRESHOLD) triggerLeak();
  }
}

// ---------- аккумулятор и pH ----------
float vbat = NAN, phValue = NAN, phVolts = NAN;
unsigned long lastAdcMs = 0, lowSinceMs = 0, lastPhMs = 0;

void triggerLowBat() {
  if (lowBatLatched) return;
  lowBatLatched = true;
  conveyorOn = false;
  conveyorOut = 0;
  lightPct = 0;
  pwmWrite(PIN_CONVEYOR, CH_CONV, 0);
  pwmWrite(PIN_LIGHT, CH_LIGHT, 0);
  stopMotorsNow();
  driversEnable(false);
  Serial.println("LOWBAT");
  Serial.printf("# АККУМУЛЯТОР РАЗРЯЖЕН: %.2f В. Всё остановлено до перезагрузки ESP32\n", vbat);
}

void adcPoll(unsigned long now) {
  if (now - lastAdcMs >= 100) {   // 10 раз в секунду, со сглаживанием
    lastAdcMs = now;
    float v = analogReadMilliVolts(PIN_VBAT) / 1000.0f * VBAT_DIVIDER * VBAT_CAL;
    vbat = isnan(vbat) ? v : vbat * 0.8f + v * 0.2f;
    if (vbat >= VBAT_PRESENT && vbat < VBAT_LOW) {
      if (lowSinceMs == 0) lowSinceMs = now;
      else if (now - lowSinceMs >= VBAT_LOW_MS) triggerLowBat();
    } else {
      lowSinceMs = 0;
    }
  }
  if (PH_ENABLED && now - lastPhMs >= 1000) {
    lastPhMs = now;
    uint32_t mv = 0;
    for (int i = 0; i < 16; i++) mv += analogReadMilliVolts(PIN_PH);
    phVolts = mv / 16.0f / 1000.0f * PH_DIVIDER;
    float ph = 7.0f - (phVolts - PH_V7) * 3.0f / (PH_V4 - PH_V7);
    phValue = (ph >= 0 && ph <= 14) ? ph : NAN;
  }
}

float vbatReport() { return (!isnan(vbat) && vbat >= VBAT_PRESENT) ? vbat : NAN; }

// ---------- команды ----------
bool parseIntStrict(String s, int& out) {
  s.trim();
  if (s.length() == 0 || s.length() > 6) return false;
  unsigned int i = (s[0] == '-' || s[0] == '+') ? 1 : 0;
  if (i >= s.length()) return false;
  for (; i < s.length(); i++) if (!isDigit(s[i])) return false;
  out = s.toInt();
  return true;
}

void printDiag() {
  Serial.printf("# diag: leak_raw=%d (порог %d) vbat=%.2f ph_v=%.3f temp=%.2f gps_lines=%lu fix=%d "
                "L=%d R=%d conv=%d light=%d failsafe=%d leak=%d lowbat=%d\n",
                leakRaw, LEAK_THRESHOLD, vbat, phVolts, waterTemp, nmeaLines, gpsHasFix(),
                outL, outR, conveyorOut, lightPct, failsafe, leakLatched, lowBatLatched);
}

bool handleLine(String line) {
  line.trim();
  if (line.length() == 0) return false;
  int c1 = line.indexOf(',');
  String kind = c1 < 0 ? line : line.substring(0, c1);
  kind.toUpperCase();
  int a, b;
  if (kind == "M" && c1 > 0) {
    int c2 = line.indexOf(',', c1 + 1);
    if (c2 < 0 || !parseIntStrict(line.substring(c1 + 1, c2), a) || !parseIntStrict(line.substring(c2 + 1), b))
      return false;
    targetL = constrain(a, -MAX_POWER, MAX_POWER);
    targetR = constrain(b, -MAX_POWER, MAX_POWER);
  } else if (kind == "C" && c1 > 0) {
    if (!parseIntStrict(line.substring(c1 + 1), a) || (a != 0 && a != 1)) return false;
    conveyorOn = a == 1;
  } else if (kind == "L" && c1 > 0) {
    if (!parseIntStrict(line.substring(c1 + 1), a) || a < 0 || a > 100) return false;
    lightPct = a;
  } else if (kind == "S" && c1 < 0) {
    targetL = targetR = outL = outR = 0;   // стоп — сразу, без плавного торможения
    applyMotors();
    conveyorOn = false;
  } else if (kind == "?" && c1 < 0) {
    printDiag();
    return true;                           // диагностика не продлевает failsafe
  } else {
    return false;
  }
  lastCmdMs = millis();
  if (failsafe) Serial.println("# команды пошли — failsafe снят");
  failsafe = false;
  return true;
}

void sendTelemetry() {
  double lat = gpsHasFix() ? gpsLat : NAN, lon = gpsHasFix() ? gpsLon : NAN;
  Serial.printf("T,%.6f,%.6f,%d,%.2f,%.2f,%.2f\n", lat, lon, leakLatched ? 1 : 0, waterTemp, phValue, vbatReport());
  if (leakLatched) Serial.println("LEAK");
  if (lowBatLatched) Serial.println("LOWBAT");
}

// ---------- setup / loop ----------
void setup() {
  // драйверы выключены, пока ШИМ не настроен
  pinMode(PIN_L_EN, OUTPUT);
  pinMode(PIN_R_EN, OUTPUT);
  driversEnable(false);
  pinMode(PIN_LED, OUTPUT);
  pinMode(PIN_LEAK_PWR, OUTPUT);
  digitalWrite(PIN_LEAK_PWR, LOW);
  pinMode(PIN_LEAK, INPUT);
  pinMode(PIN_DS18B20, OUTPUT_OPEN_DRAIN);
  digitalWrite(PIN_DS18B20, HIGH);
  analogSetAttenuation(ADC_11db);          // диапазон 0..~3,1 В

  pwmSetup(PIN_L_RPWM, CH_L_R, PWM_MOTOR_FREQ);
  pwmSetup(PIN_L_LPWM, CH_L_L, PWM_MOTOR_FREQ);
  pwmSetup(PIN_R_RPWM, CH_R_R, PWM_MOTOR_FREQ);
  pwmSetup(PIN_R_LPWM, CH_R_L, PWM_MOTOR_FREQ);
  pwmSetup(PIN_CONVEYOR, CH_CONV, PWM_AUX_FREQ);
  pwmSetup(PIN_LIGHT, CH_LIGHT, PWM_AUX_FREQ);
  applyMotors();
  pwmWrite(PIN_CONVEYOR, CH_CONV, 0);
  pwmWrite(PIN_LIGHT, CH_LIGHT, 0);
  driversEnable(true);

  Serial.begin(115200);
  Serial2.begin(9600, SERIAL_8N1, PIN_GPS_RX, PIN_GPS_TX);
  delay(100);
  Serial.println("# === CaspianGuard ESP32 (BTS7960) ===");
  Serial.printf("# протечка: %s, DS18B20: %s, pH: %s\n", LEAK_ENABLED ? "вкл" : "ВЫКЛ",
                TEMP_ENABLED ? "вкл" : "ВЫКЛ", PH_ENABLED ? "вкл" : "выкл");
  Serial.println("# жду команды от Raspberry Pi...");
  lastCmdMs = millis();
}

void loop() {
  unsigned long now = millis();

  // 1. команды от Pi
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\n') { handleLine(serialBuf); serialBuf = ""; }
    else if (c != '\r' && serialBuf.length() < 64) serialBuf += c;
  }

  // 2. датчики
  gpsPoll();
  leakPoll(now);
  tempPoll(now);
  adcPoll(now);

  // 3. FAILSAFE
  if (!failsafe && now - lastCmdMs > FAILSAFE_MS) {
    failsafe = true;
    targetL = targetR = 0;
    conveyorOn = false;
    Serial.println("# FAILSAFE: нет команд больше 1 секунды — моторы стоп");
  }
  if (halted()) { targetL = targetR = 0; conveyorOn = false; }

  // 4. плавное изменение мощности
  if (now - lastRampMs >= 20) {
    lastRampMs = now;
    outL = stepTowards(outL, targetL, RAMP_STEP);
    outR = stepTowards(outR, targetR, RAMP_STEP);
    applyMotors();
    conveyorOut = stepTowards(conveyorOut, conveyorOn ? CONVEYOR_POWER : 0, CONVEYOR_STEP);
    pwmWrite(PIN_CONVEYOR, CH_CONV, conveyorOut);
    pwmWrite(PIN_LIGHT, CH_LIGHT, lightPct);
  }

  // 5. телеметрия
  if (now - lastTelemetryMs >= TELEMETRY_MS) {
    lastTelemetryMs = now;
    sendTelemetry();
  }

  // 6. светодиод: часто мигает = протечка/аккумулятор, горит = команды идут, редко мигает = жду команд
  unsigned long period = halted() ? 100 : (failsafe ? 1000 : 0);
  if (period == 0) digitalWrite(PIN_LED, HIGH);
  else if (now - lastLedMs >= period) { lastLedMs = now; ledState = !ledState; digitalWrite(PIN_LED, ledState); }
}
