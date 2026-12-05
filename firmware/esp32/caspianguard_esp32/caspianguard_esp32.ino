/*
 * CaspianGuard AI — прошивка ESP32 (ESP32-WROOM-32 DevKit)
 * ----------------------------------------------------------
 * Raspberry Pi ("мозг") подключён к ESP32 USB-кабелем. ESP32 читает GPS и датчики (температура и pH воды,
 * аккумулятор, протечка, 3× DHT11, 2× газ MQ, 3× water sensor, бункер HC-SR04), включает подводный свет
 * и местную тревогу (мигалка + зуммер) и следит за безопасностью.
 * Основная схема: моторы движения и конвейер крутит REV Control Hub (firmware/control_hub), а ESP32 — датчики.
 * Старый режим (ESP32_MOTORS 1): ESP32 ещё и крутит моторы через два драйвера BTS7960 и конвейер через MOSFET.
 *
 * Протокол (одна строка = одна команда, конец строки '\n', USB Serial 115200):
 *   Pi -> ESP32:
 *     M,<лев>,<прав>   моторы, мощность -100..100 (минус = назад)     пример: M,60,-40
 *     C,1 / C,0        конвейер вкл / выкл
 *     L,<0..100>       яркость подводного света, %                     пример: L,70
 *     S                стоп: моторы 0 сразу, конвейер выкл (свет не трогаем)
 *     A,1 / A,0        местная тревога (мигалка + зуммер) вкл / выкл
 *     ?                диагностика: "сырые" значения датчиков (для калибровки)
 *     D                диагностика DHT11: уровень линии в покое и результат чтения (только на стенде, блокирует 3–7 с)
 *   ESP32 -> Pi:
 *     T,<lat>,<lon>,<leak>,<temp>,<ph>,<vbat>   раз в секунду. Нет значения = nan
 *     E,<hum1>,<hum2>,<hum3>,<gas1>,<gas2>,<water1>,<water2>,<water3>
 *                      раз в секунду, через 0,5 с после T: влажность DHT11 (%), газ MQ (В на выходе датчика 0..5),
 *                      water sensor (В, 0..3,3). Нет датчика = nan
 *     B,<pct>,<cm>     бункер HC-SR04 (только если HOPPER_ENABLED 1): заполнение %, расстояние до мусора, см
 *     LEAK             протечка! (сразу и потом каждую секунду)   — моторы стоп до перезагрузки ESP32
 *     LOWBAT           аккумулятор ниже VBAT_LOW (каждую секунду) — всё стоп до перезагрузки ESP32
 *     # ...            строки для человека (Pi их пропускает)
 *
 * БЕЗОПАСНОСТЬ:
 *   - нет команд дольше 1 с -> моторы и конвейер стоп (failsafe);
 *   - протечка -> моторы и конвейер стоп, драйверы выключены (EN = LOW);
 *   - аккумулятор < 11,4 В дольше 3 с -> всё стоп, мигает светодиод на плате.
 *
 * Библиотеки: DHT sensor library (Adafruit) + Adafruit Unified Sensor — PlatformIO ставит их сам (lib_deps),
 * в Arduino IDE — через Library Manager. DS18B20 и ADS1115 читаются своим маленьким кодом (ADS1115 — через Wire).
 *
 * Сборка и прошивка (подробно — firmware/esp32/README.md):
 *   PlatformIO:  cd firmware/esp32 && pio run -t upload && pio device monitor
 *   Arduino IDE: открыть этот файл, плата "ESP32 Dev Module", монитор порта 115200.
 */

#include <Arduino.h>
#include "driver/gpio.h"
#include <Wire.h>     // входит в пакет плат ESP32 (нужен для ADS1115)
#include "esp_timer.h"
#include <DHT.h>     // DHT sensor library by Adafruit (+ Adafruit Unified Sensor), см. platformio.ini

// =====================================================================
//  НАСТРОЙКИ — меняй здесь
// =====================================================================

// ---- Что подключено (0 = нет, 1 = есть). Эти три флага проверяются при сборке. ----
// Моторы на ESP32 (старый режим, 2× BTS7960). В основной схеме моторы на REV Control Hub — можно поставить 0.
#ifndef ESP32_MOTORS
#define ESP32_MOTORS   0
#endif
// Модуль ADS1115 (I2C, SDA 21 / SCL 5): ещё 4 аналоговых входа. Сейчас не нужен: газ и вода сидят прямо
// на ADC1 (MQ 33/35, water 32/34). Пригодится, чтобы вернуть pH, протечку или DS18B20 (их пины заняты).
#ifndef ADS_ENABLED
#define ADS_ENABLED    0
#endif
// Датчик уровня бункера HC-SR04 (TRIG 18, ECHO 19 через делитель). Занимает пины правого BTS7960,
// поэтому только вместе с ESP32_MOTORS 0 (моторы на Control Hub).
#ifndef HOPPER_ENABLED
#define HOPPER_ENABLED 0
#endif

#if HOPPER_ENABLED && ESP32_MOTORS
#error "HC-SR04 занимает пины 18/19 правого BTS7960: поставь ESP32_MOTORS 0 (моторы на Control Hub) или HOPPER_ENABLED 0"
#endif
#if ESP32_MOTORS
#error "DHT11 №3 теперь на пине 27 — это EN левого BTS7960. Моторы на ESP32 с этой схемой не работают: перенеси DHT3 или моторы"
#endif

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
const bool LEAK_ENABLED   = false;  // ПИН 34 ТЕПЕРЬ ЗАНЯТ MQ №2 — протечку без нового пина не включить
const int  LEAK_THRESHOLD = 1500;  // 0..4095: выше — вода. Сухой датчик даёт ~0, мокрый — 1500..4000
const unsigned long LEAK_PERIOD_MS = 2000;  // как часто мерить (питание включается только на время замера)
const unsigned long LEAK_SETTLE_MS = 10;

// ---- Температура воды DS18B20 ----
const bool TEMP_ENABLED = false;   // ПИН 33 ТЕПЕРЬ ЗАНЯТ MQ №1 — DS18B20 без нового пина не включить

// ---- pH (по желанию) ----
const bool  PH_ENABLED = false;    // ПИН 35 ТЕПЕРЬ ЗАНЯТ MQ №2 — pH без нового пина не включить
const float PH_DIVIDER = 1.5;      // делитель 10к (сверху) / 20к (снизу): (10+20)/20
const float PH_V7 = 2.50;          // напряжение модуля в буферном растворе pH 7 (команда ? покажет "ph_v")
const float PH_V4 = 3.05;          // напряжение модуля в буферном растворе pH 4

// ---- Влажность воздуха: 3× DHT11 (внутри корпуса / снаружи — как решите) ----
const bool DHT_ENABLED[3] = {true, true, true};  // датчик не подключён — false (иначе в E будет nan, это не страшно)
const unsigned long DHT_STEP_MS = 700;   // датчики опрашиваются по очереди: каждый раз в 2,1 с (DHT11 — не чаще 1 с)

// ---- Газ: 2× MQ (питание 5 В, выход AO через делитель 10 кОм сверху / 10 кОм снизу) ----
const bool  GAS_ENABLED[2] = {true, true};
const float GAS_DIVIDER    = 2.0;        // (10+10)/10: на пине 0..2,5 В, в E — напряжение самого датчика 0..5 В
                                         // делитель 10к/20к — поставь 1.5 ((10+20)/20)
// MQ нужно прогреться 1–3 минуты после включения: первые значения завышены — это нормально.

// ---- Water sensor: 3 шт. (питание 3,3 В, выход S прямо на вход — без делителя) ----
const bool WATER_ENABLED[3] = {true, true, false};  // №3 нет (сгоревший отключён) — в E будет nan

// ---- Местная тревога: мигалка + зуммер через MOSFET (команда A,1 / A,0) ----
const unsigned long ALARM_PULSE_MS = 0;  // 0 = выход горит постоянно; 500 = пищит/мигает 0,5 с вкл / 0,5 с выкл

// ---- Бункер HC-SR04 (только HOPPER_ENABLED 1) ----
const float HOPPER_EMPTY_CM = 30.0;      // расстояние от датчика до дна пустого бункера
const float HOPPER_FULL_CM  = 5.0;       // расстояние, когда бункер полный

// ---- Аккумулятор ----
// Пин 36 свободен, но делитель АКБ не подключён: напряжение не меряется, в T nan, защиты LOWBAT нет.
// Подключишь делитель 47к/10к на пин 36 — поставь true. Без делителя не включай: "висящий" пин может дать ложный разряд.
const bool  VBAT_ENABLED = false;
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
const int PIN_LEAK     = 34;       // датчик протечки S — СЕЙЧАС ЗАНЯТ water sensor №2 (LEAK_ENABLED должен быть false)
const int PIN_LEAK_PWR = 22;       // питание датчика протечки
const int PIN_DS18B20  = 33;       // DS18B20 DATA — СЕЙЧАС ЗАНЯТ MQ №1 (TEMP_ENABLED должен быть false)
const int PIN_PH       = 35;       // pH через делитель — СЕЙЧАС ЗАНЯТ MQ №2 (PH_ENABLED должен быть false)
const int PIN_VBAT     = 36;       // АКБ через делитель 47к/10к (VP, только вход). Свободен, VBAT_ENABLED = false
const int PIN_LED      = 2;        // встроенный светодиод
// датчики по схеме офиса (декабрь 2026)
const int PIN_DHT[3]   = {14, 15, 27};  // DHT11 DATA (модуль с резистором 10 кОм к 3,3 В). 27 = бывший EN левого BTS7960
const int PIN_GAS1     = 33;       // MQ №1 AO -> 10к -> пин, пин -> 10к -> GND (ADC1). 33 = бывший DS18B20
const int PIN_GAS2     = 35;       // MQ №2 AO -> 10к -> пин, пин -> 10к -> GND (ADC1, только вход). 35 = бывший pH
const int PIN_WATER1   = 32;       // water sensor №1 S напрямую (ADC1)
const int PIN_WATER2   = 34;       // water sensor №2 S напрямую (ADC1, только вход). 34 = бывшая протечка
const int PIN_WATER3   = 39;       // water sensor №3 — не подключён (WATER_ENABLED[2] = false), пин 39 свободен
const int PIN_ALARM    = 12;       // MOSFET мигалки и зуммера. ОБЯЗАТЕЛЬНО 10 кОм затвор–GND: при включении пин 12 должен быть LOW
const int PIN_SDA      = 21;       // I2C ADS1115
const int PIN_SCL      = 5;
const int PIN_HOPPER_TRIG = 18;    // HC-SR04 (только ESP32_MOTORS 0)
const int PIN_HOPPER_ECHO = 19;    // ECHO 5 В -> делитель 1 кОм сверху / 2 кОм снизу -> пин 19
const uint8_t ADS_ADDR = 0x48;     // ADDR модуля -> GND
// каналы ADS1115 сейчас не используются в E (газ и вода — прямо на пинах 33/35 и 32/34)

static_assert(!LEAK_ENABLED, "пин 34 занят water sensor №2: для датчика протечки нужен другой пин");
static_assert(!PH_ENABLED,   "пин 35 занят MQ №2: для pH нужен другой пин");
static_assert(!TEMP_ENABLED, "пин 33 занят MQ №1: для DS18B20 нужен другой пин");

const unsigned long TELEMETRY_MS   = 1000;
const unsigned long SENSORS_OFFSET_MS = 500;   // строка E — между строками T: ESP32 "подаёт голос" каждые 0,5 с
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
bool ledState = false, sensorsPending = false;
String serialBuf;

// ---------- моторы (BTS7960: RPWM = вперёд, LPWM = назад) ----------
// мощность 0..100 -> скважность ШИМ с учётом "мёртвой зоны" медленного мотора
int powerToDuty(int a) {
  if (a < DEADBAND) return 0;
  return MIN_DUTY + (long)(100 - MIN_DUTY) * a / 100;
}

void motorWrite(int side, int p) {   // side 0 = левый, 1 = правый; p = -100..100
  if (!ESP32_MOTORS) return;         // моторы на Control Hub — пины BTS7960 не трогаем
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
#if ESP32_MOTORS
  digitalWrite(PIN_L_EN, on ? HIGH : LOW);
  digitalWrite(PIN_R_EN, on ? HIGH : LOW);
#else
  (void)on;   // моторы на Control Hub; пин 27 (бывший L_EN) теперь DHT11 №3 — не трогаем
#endif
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
  if (VBAT_ENABLED && now - lastAdcMs >= 100) {   // 10 раз в секунду, со сглаживанием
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

// ---------- DHT11: библиотека Adafruit "DHT sensor library" ----------
// Датчики опрашиваются по очереди, один за вызов. read() блокирует ~25 мс (старт 20 мс + 40 бит).
DHT dhtSensors[3] = {DHT(PIN_DHT[0], DHT11), DHT(PIN_DHT[1], DHT11), DHT(PIN_DHT[2], DHT11)};
float humidity[3] = {NAN, NAN, NAN};
uint8_t dhtFails[3] = {0, 0, 0};
int dhtIdx = 0;
unsigned long dhtLastMs = 0;
unsigned long dhtReadMs[3] = {0, 0, 0};   // когда датчик опрашивали последний раз (DHT11 — не чаще раза в 1 с)
portMUX_TYPE dhtMux = portMUX_INITIALIZER_UNLOCKED;

// ждать уровень level не дольше timeoutUs; вернуть сколько ждали (мкс) или -1
static int dhtWait(gpio_num_t pin, int level, int timeoutUs) {
  int64_t t0 = esp_timer_get_time();
  while (gpio_get_level(pin) != level) {
    if (esp_timer_get_time() - t0 > timeoutUs) return -1;
  }
  return (int)(esp_timer_get_time() - t0);
}

void dhtBegin() {
  for (int i = 0; i < 3; i++) if (DHT_ENABLED[i]) dhtSensors[i].begin();
}

// прочитать датчик i библиотекой; влажность в hum (или NAN)
static bool dhtReadOne(int i, float& hum, float& temp) {
  bool ok = dhtSensors[i].read(true);          // true: читать сейчас, без 2-секундного кэша библиотеки
  dhtReadMs[i] = millis();
  hum  = ok ? dhtSensors[i].readHumidity()    : NAN;   // берут уже прочитанные данные, датчик не трогают
  temp = ok ? dhtSensors[i].readTemperature() : NAN;
  return ok && !isnan(hum);
}

void dhtPoll(unsigned long now) {
  if (now - dhtLastMs < DHT_STEP_MS) return;
  dhtLastMs = now;
  for (int k = 0; k < 3 && !DHT_ENABLED[dhtIdx]; k++) dhtIdx = (dhtIdx + 1) % 3;
  if (!DHT_ENABLED[dhtIdx]) return;
  int i = dhtIdx;
  dhtIdx = (dhtIdx + 1) % 3;
  float h, t;
  if (dhtReadOne(i, h, t)) { humidity[i] = h; dhtFails[i] = 0; }
  else if (++dhtFails[i] >= 3) humidity[i] = NAN;   // 3 ошибки подряд — датчика нет
}

// ---------- Диагностика DHT (команда D, только на стенде: блокирует loop на 3–7 с) ----------
// Ручной старт: отвечает ли датчик вообще. Библиотека говорит только "получилось / нет",
// поэтому причину ошибки выясняем сами.
// 0 = датчик ответил, 1 = линия не поднялась после отпускания (прижата к GND), 2 = нет ответа (таймаут)
static int dhtProbe(int pin) {
  gpio_num_t gp = (gpio_num_t)pin;
  pinMode(pin, OUTPUT);
  digitalWrite(pin, LOW);
  delay(20);
  pinMode(pin, INPUT_PULLUP);
  int rc = 0;
  portENTER_CRITICAL(&dhtMux);
  if (dhtWait(gp, 1, 100) < 0) rc = 1;          // после отпускания линия должна подняться
  else if (dhtWait(gp, 0, 300) < 0) rc = 2;     // датчик отвечает низким уровнем через 20–40 мкс
  portEXIT_CRITICAL(&dhtMux);
  return rc;
}

static void dhtWaitQuiet(int i) {                // DHT11 нельзя опрашивать чаще раза в секунду
  unsigned long since = millis() - dhtReadMs[i];
  if (since < 1100) delay(1100 - since);
}

void dhtDiag() {
  Serial.println("# DHT диагностика (loop стоит несколько секунд):");
  for (int i = 0; i < 3; i++) {
    int pin = PIN_DHT[i];
    if (!DHT_ENABLED[i]) { Serial.printf("# DHT%d пин %d: выключен (DHT_ENABLED)\n", i + 1, pin); continue; }
    dhtWaitQuiet(i);
    // уровень в покое. С pulldown ESP32 (~45 кОм к GND) единица будет только если резистор
    // модуля (10 кОм) тянет линию к живым 3,3 В. Без подтяжек — что на линии "само по себе".
    pinMode(pin, INPUT_PULLDOWN);
    delay(5);
    int lvlPd = digitalRead(pin);
    pinMode(pin, INPUT);
    delay(2);
    int lvlFree = digitalRead(pin);
    // напряжение не меряем: на этих пинах (ADC2) analogReadMilliVolts показывал 3135 мВ при цифровом нуле
    pinMode(pin, INPUT_PULLUP);

    float h, t;
    bool ok = dhtReadOne(i, h, t);
    if (ok) {
      Serial.printf("# DHT%d пин %d: покой с pulldown=%d, без подтяжек=%d | библиотека: OK, влажность %.0f%%, темп %.0f C\n",
                    i + 1, pin, lvlPd, lvlFree, h, t);
      continue;
    }
    dhtWaitQuiet(i);
    int rc = dhtProbe(pin);
    dhtReadMs[i] = millis();
    pinMode(pin, INPUT_PULLUP);
    const char* why =
        rc == 1 ? "линия прижата к GND (замыкание DATA на GND или датчик без питания тянет вниз)" :
        rc == 2 ? (lvlPd ? "подтяжка есть, но датчик молчит: мёртв, нет GND, или на этом пине не DHT" :
                           "нет подтяжки к 3,3 В: нет питания VCC/GND, нет резистора или провод DATA не на этом пине") :
                  "датчик отвечает, но данные битые: плохой контакт, длинный провод, помехи";
    // одной строкой, чтобы Pi не получил кусок без "#"
    Serial.printf("# DHT%d пин %d: покой с pulldown=%d, без подтяжек=%d | библиотека: ОШИБКА | ручной старт: %s -> %s\n",
                  i + 1, pin, lvlPd, lvlFree,
                  rc == 1 ? "код 1 (линия LOW)" : rc == 2 ? "код 2 (таймаут, нет ответа)" : "код 0 (ответ есть)", why);
    if (pin == 0)
      Serial.println("#   (на GPIO0 стоит подтяжка 10 кОм самой платы ESP32 для кнопки BOOT: единица тут не доказывает питание DHT)");
  }
}

// ---------- ADS1115 (I2C): свой маленький код поверх Wire ----------
float adsVolts[4] = {NAN, NAN, NAN, NAN};
bool adsFound = false, adsBusy = false, adsWarned = false;
int adsCh = 0;
unsigned long adsT0 = 0, adsNextMs = 0;

bool adsWrite(uint8_t reg, uint16_t v) {
  Wire.beginTransmission(ADS_ADDR);
  Wire.write(reg);
  Wire.write((uint8_t)(v >> 8));
  Wire.write((uint8_t)(v & 0xFF));
  return Wire.endTransmission() == 0;
}

bool adsRead(uint8_t reg, int16_t& out) {
  Wire.beginTransmission(ADS_ADDR);
  Wire.write(reg);
  if (Wire.endTransmission() != 0) return false;
  if (Wire.requestFrom((int)ADS_ADDR, 2) != 2) return false;
  uint8_t hi = Wire.read(), lo = Wire.read();
  out = (int16_t)((hi << 8) | lo);
  return true;
}

void adsPoll(unsigned long now) {
  if (!ADS_ENABLED) return;
  if (!adsBusy && (long)(now - adsNextMs) >= 0) {
    adsNextMs = now + 50;
    // однократное измерение: OS=1, вход AINx против GND, ±4,096 В, 128 изм./с, компаратор выключен
    uint16_t cfg = 0x8000 | ((uint16_t)(4 + adsCh) << 12) | (1 << 9) | (1 << 8) | (4 << 5) | 0x03;
    adsFound = adsWrite(0x01, cfg);
    if (adsFound) { adsBusy = true; adsT0 = now; adsWarned = false; }
    else {
      for (int i = 0; i < 4; i++) adsVolts[i] = NAN;
      if (!adsWarned) { adsWarned = true; Serial.println("# ADS1115 не отвечает (проверь SDA 21, SCL 5, питание 3,3 В, ADDR -> GND)"); }
      adsNextMs = now + 2000;   // повтор не чаще раза в 2 с
    }
  }
  if (adsBusy && now - adsT0 >= 10) {   // измерение длится ~8 мс
    adsBusy = false;
    int16_t raw;
    adsVolts[adsCh] = adsRead(0x00, raw) ? max(0, (int)raw) * 4.096f / 32768.0f : NAN;
    adsCh = (adsCh + 1) % 4;
  }
}

// ---------- газ и water sensor ----------
float gasV[2] = {NAN, NAN}, waterV[3] = {NAN, NAN, NAN};
unsigned long lastAnalogMs = 0;

float readPinVolts(int pin) {
  uint32_t mv = 0;
  for (int i = 0; i < 8; i++) mv += analogReadMilliVolts(pin);
  return mv / 8.0f / 1000.0f;
}

void analogSensorsPoll(unsigned long now) {
  if (now - lastAnalogMs < 250) return;
  lastAnalogMs = now;
  gasV[0]   = GAS_ENABLED[0]   ? readPinVolts(PIN_GAS1) * GAS_DIVIDER : NAN;
  waterV[0] = WATER_ENABLED[0] ? readPinVolts(PIN_WATER1) : NAN;
  gasV[1]   = GAS_ENABLED[1]   ? readPinVolts(PIN_GAS2) * GAS_DIVIDER : NAN;
  waterV[1] = WATER_ENABLED[1] ? readPinVolts(PIN_WATER2) : NAN;
  waterV[2] = WATER_ENABLED[2] ? readPinVolts(PIN_WATER3) : NAN;
}

// ---------- бункер HC-SR04 ----------
float hopperCm = NAN, hopperPct = NAN;
unsigned long lastHopperMs = 0;

void hopperPoll(unsigned long now) {
  if (!HOPPER_ENABLED || now - lastHopperMs < 500) return;
  lastHopperMs = now;
  digitalWrite(PIN_HOPPER_TRIG, LOW);
  delayMicroseconds(2);
  digitalWrite(PIN_HOPPER_TRIG, HIGH);
  delayMicroseconds(10);
  digitalWrite(PIN_HOPPER_TRIG, LOW);
  unsigned long us = pulseIn(PIN_HOPPER_ECHO, HIGH, 25000);   // не дольше 25 мс (~4 м)
  if (us == 0) { hopperCm = hopperPct = NAN; return; }
  float cm = us / 58.0f;
  hopperCm = isnan(hopperCm) ? cm : hopperCm * 0.7f + cm * 0.3f;
  float pct = (HOPPER_EMPTY_CM - hopperCm) * 100.0f / (HOPPER_EMPTY_CM - HOPPER_FULL_CM);
  hopperPct = constrain(pct, 0.0f, 100.0f);
}

// ---------- местная тревога ----------
bool alarmOn = false;

void alarmUpdate(unsigned long now) {
  bool level = alarmOn && (ALARM_PULSE_MS == 0 || (now / ALARM_PULSE_MS) % 2 == 0);
  digitalWrite(PIN_ALARM, level ? HIGH : LOW);
}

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
  Serial.printf("# diag: hum=%.0f/%.0f/%.0f gas_v=%.2f/%.2f water_v=%.2f/%.2f/%.2f ads=%d(%s) "
                "hopper=%.1fcm %.0f%% alarm=%d motors_on_esp32=%d\n",
                humidity[0], humidity[1], humidity[2], gasV[0], gasV[1], waterV[0], waterV[1], waterV[2],
                ADS_ENABLED, ADS_ENABLED ? (adsFound ? "есть" : "НЕТ") : "выкл", hopperCm, hopperPct, alarmOn,
                ESP32_MOTORS);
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
  } else if (kind == "A" && c1 > 0) {
    if (!parseIntStrict(line.substring(c1 + 1), a) || (a != 0 && a != 1)) return false;
    if (alarmOn != (a == 1)) Serial.println(a == 1 ? "# ТРЕВОГА: мигалка и зуммер ВКЛ" : "# тревога выкл");
    alarmOn = a == 1;
    alarmUpdate(millis());
  } else if (kind == "S" && c1 < 0) {
    targetL = targetR = outL = outR = 0;   // стоп — сразу, без плавного торможения
    applyMotors();
    conveyorOn = false;
  } else if (kind == "?" && c1 < 0) {
    printDiag();
    return true;                           // диагностика не продлевает failsafe
  } else if (kind == "D" && c1 < 0) {
    dhtDiag();
    return true;                           // тоже не продлевает failsafe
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

void sendSensors() {
  Serial.printf("E,%.0f,%.0f,%.0f,%.2f,%.2f,%.2f,%.2f,%.2f\n", humidity[0], humidity[1], humidity[2],
                gasV[0], gasV[1], waterV[0], waterV[1], waterV[2]);
  if (HOPPER_ENABLED) Serial.printf("B,%.0f,%.1f\n", hopperPct, hopperCm);
}

// ---------- setup / loop ----------
void setup() {
#if ESP32_MOTORS
  // драйверы выключены, пока ШИМ не настроен
  pinMode(PIN_L_EN, OUTPUT);
  pinMode(PIN_R_EN, OUTPUT);
  driversEnable(false);
#endif
  pinMode(PIN_LED, OUTPUT);
  pinMode(PIN_LEAK_PWR, OUTPUT);
  digitalWrite(PIN_LEAK_PWR, LOW);
  if (TEMP_ENABLED) {                      // иначе пин 33 — вход MQ №1, не трогаем
    pinMode(PIN_DS18B20, OUTPUT_OPEN_DRAIN);
    digitalWrite(PIN_DS18B20, HIGH);
  }
  pinMode(PIN_ALARM, OUTPUT);
  digitalWrite(PIN_ALARM, LOW);
  dhtBegin();
  pinMode(PIN_GAS1, INPUT);
  pinMode(PIN_GAS2, INPUT);
  pinMode(PIN_WATER1, INPUT);
  pinMode(PIN_WATER2, INPUT);
  if (WATER_ENABLED[2]) pinMode(PIN_WATER3, INPUT);
  analogSetAttenuation(ADC_11db);          // диапазон 0..~3,1 В
#if ADS_ENABLED
  Wire.begin(PIN_SDA, PIN_SCL, 100000);
#endif
#if HOPPER_ENABLED
  pinMode(PIN_HOPPER_TRIG, OUTPUT);
  digitalWrite(PIN_HOPPER_TRIG, LOW);
  pinMode(PIN_HOPPER_ECHO, INPUT);
#endif

#if ESP32_MOTORS
  pwmSetup(PIN_L_RPWM, CH_L_R, PWM_MOTOR_FREQ);
  pwmSetup(PIN_L_LPWM, CH_L_L, PWM_MOTOR_FREQ);
  pwmSetup(PIN_R_RPWM, CH_R_R, PWM_MOTOR_FREQ);
  pwmSetup(PIN_R_LPWM, CH_R_L, PWM_MOTOR_FREQ);
#endif
  pwmSetup(PIN_CONVEYOR, CH_CONV, PWM_AUX_FREQ);
  pwmSetup(PIN_LIGHT, CH_LIGHT, PWM_AUX_FREQ);
  applyMotors();
  pwmWrite(PIN_CONVEYOR, CH_CONV, 0);
  pwmWrite(PIN_LIGHT, CH_LIGHT, 0);
  driversEnable(true);

  Serial.begin(115200);
  Serial2.begin(9600, SERIAL_8N1, PIN_GPS_RX, PIN_GPS_TX);
  delay(100);
  Serial.println("# === CaspianGuard ESP32 ===");
  Serial.printf("# протечка: %s, DS18B20: %s, pH: %s, АКБ: %s\n", LEAK_ENABLED ? "вкл" : "ВЫКЛ",
                TEMP_ENABLED ? "вкл" : "ВЫКЛ", PH_ENABLED ? "вкл" : "выкл",
                VBAT_ENABLED ? "вкл" : "НЕ МЕРЯЕТСЯ (делитель на пин 36 не подключён)");
  Serial.println("# пины: DHT 14/15/27, MQ 33/35, water 32/34 (№3 нет), GPS 16/17");
  Serial.printf("# моторы на ESP32 (BTS7960): %s, ADS1115: %s, бункер HC-SR04: %s\n",
                ESP32_MOTORS ? "да" : "нет (Control Hub)", ADS_ENABLED ? "вкл" : "выкл", HOPPER_ENABLED ? "вкл" : "выкл");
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
  dhtPoll(now);
  adsPoll(now);
  analogSensorsPoll(now);
  hopperPoll(now);
  alarmUpdate(now);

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

  // 5. телеметрия: T, через 0,5 с — E (Pi считает ESP32 пропавшей, если она молчит дольше 1 с)
  if (now - lastTelemetryMs >= TELEMETRY_MS) {
    lastTelemetryMs = now;
    sensorsPending = true;
    sendTelemetry();
  }
  if (sensorsPending && now - lastTelemetryMs >= SENSORS_OFFSET_MS) {
    sensorsPending = false;
    sendSensors();
  }

  // 6. светодиод: часто мигает = протечка/аккумулятор, горит = команды идут, редко мигает = жду команд
  unsigned long period = halted() ? 100 : (failsafe ? 1000 : 0);
  if (period == 0) digitalWrite(PIN_LED, HIGH);
  else if (now - lastLedMs >= period) { lastLedMs = now; ledState = !ledState; digitalWrite(PIN_LED, ledState); }
}
