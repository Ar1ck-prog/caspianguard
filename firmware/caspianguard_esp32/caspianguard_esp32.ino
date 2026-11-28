/*
 * CaspianGuard AI — прошивка ESP32 (ESP32-WROOM-32 DevKit)
 * ----------------------------------------------------------
 * Принимает команды от "мозга" (ПК на берегу по Wi-Fi/UDP или Raspberry Pi по USB Serial)
 * и управляет двумя моторами лодки, сборщиком мусора и тревогой.
 *
 * Протокол (одна команда = одна строка, конец '\n'):
 *   M,L<-100..100>,R<-100..100>   моторы, например  M,L60,R40
 *   C,<0|1>                       сборщик выкл/вкл   C,1
 *   A,<0|1>                       тревога выкл/вкл   A,1
 *   S                             стоп всего
 * Ответ раз в 0.5 с:  ST,<L>,<R>,<C>,<A>,<failsafe>
 *
 * FAILSAFE: нет команд больше 1 секунды -> моторы стоп, сборщик выкл.
 *
 * Только стандартные библиотеки из пакета плат ESP32 (WiFi, WiFiUdp). Ничего доустанавливать не нужно.
 * Arduino IDE: Плата "ESP32 Dev Module", скорость монитора порта 115200.
 */

#include <WiFi.h>
#include <WiFiUdp.h>

// =====================================================================
//  НАСТРОЙКИ — меняй здесь
// =====================================================================

// ---- Тип контроллера моторов. Оставь ОДНУ строку без // в начале ----
#define DRIVER_RC_ESC        // контроллер (ESC) от RC-лодки: 3 провода, сигнал как у сервопривода
// #define DRIVER_PWM_DIR    // TB6612FNG или L298N: на каждый мотор PWM + два провода направления
// #define DRIVER_DUAL_PWM   // DRV8833 или BTS7960: на каждый мотор два PWM (вперёд / назад)

// ---- Для ESC ----
const bool ESC_REVERSIBLE = true;   // ESC умеет ехать назад? (у лодочных ESC обычно да). Если нет — false
const int  ESC_MIN_US     = 1000;   // импульс "полный назад" (или "стоп" у нереверсивного), микросекунды
const int  ESC_MID_US     = 1500;   // импульс "стоп" (нейтраль)
const int  ESC_MAX_US     = 2000;   // импульс "полный вперёд"
const int  ESC_ARM_MS     = 3000;   // сколько держать нейтраль при включении (ESC "армируется", пищит)

// ---- Направление моторов: если мотор крутится не в ту сторону — поменяй на true ----
const bool INVERT_LEFT  = false;
const bool INVERT_RIGHT = false;

// ---- Ограничения ----
const int  MAX_POWER    = 100;  // максимальная мощность, % (для первых испытаний поставь 50!)
const int  RAMP_STEP    = 4;    // плавный разгон: на сколько % меняется мощность каждые 20 мс
const unsigned long FAILSAFE_MS = 1000;

// ---- Wi-Fi точка доступа (ESP32 сама создаёт сеть, роутер не нужен) ----
const char* AP_SSID     = "CaspianGuard";
const char* AP_PASSWORD = "caspian2026";   // минимум 8 символов! Поменяй на свой
const int   AP_CHANNEL  = 6;
const int   UDP_PORT    = 4210;
// Адрес ESP32 в этой сети: 192.168.4.1

// ---- Пины (подходят и для 30-, и для 38-контактной платы ESP32 DevKit) ----
// ESC: сигнальные провода (белый/жёлтый)
const int PIN_ESC_LEFT  = 25;
const int PIN_ESC_RIGHT = 26;
// TB6612 / L298N
const int PIN_L_PWM = 25, PIN_L_IN1 = 27, PIN_L_IN2 = 14;
const int PIN_R_PWM = 26, PIN_R_IN1 = 32, PIN_R_IN2 = 33;
const int PIN_STBY  = 13;   // только TB6612 (у L298N нет — ничего не подключай)
// DRV8833 / BTS7960
const int PIN_L_FWD = 25, PIN_L_REV = 27;
const int PIN_R_FWD = 26, PIN_R_REV = 32;
// Сборщик и тревога
const int PIN_COLLECTOR = 18;  // HIGH = сборщик включён (на реле/транзистор, НЕ напрямую на мотор!)
const int PIN_ALARM     = 19;  // HIGH = тревога (светодиод через резистор 220 Ом или пищалка через транзистор)
const int PIN_LED       = 2;   // встроенный синий светодиод на плате

// =====================================================================
//  Дальше обычно ничего менять не нужно
// =====================================================================

WiFiUDP udp;
IPAddress lastPeerIp;
uint16_t lastPeerPort = 0;

int targetL = 0, targetR = 0;   // что просит "мозг"
int outL = 0, outR = 0;         // что сейчас подаётся (с плавным разгоном)
bool collectorOn = false, alarmOn = false, failsafe = true;
unsigned long lastCmdMs = 0, lastRampMs = 0, lastStatusMs = 0, lastLedMs = 0;
String serialBuf;
bool ledState = false;

// ---------- PWM (совместимо с пакетом плат ESP32 версии 2.x и 3.x) ----------
const int PWM_MOTOR_FREQ = 20000;  // 20 кГц для H-моста: моторы не пищат
const int PWM_ESC_FREQ   = 50;     // 50 Гц для ESC (как у сервопривода)
const int PWM_BITS       = 14;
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

void pwmWrite(int pin, int channel, uint32_t duty) {
#if ESP_ARDUINO_VERSION_MAJOR >= 3
  (void)channel;
  ledcWrite(pin, duty);
#else
  (void)pin;
  ledcWrite(channel, duty);
#endif
}

// ---------- Моторы ----------
#if defined(DRIVER_RC_ESC)
uint32_t usToDuty(int us) {               // микросекунды -> скважность при 50 Гц (период 20000 мкс)
  return (uint32_t)((long)us * PWM_MAX / 20000L);
}
int powerToUs(int p) {
  if (ESC_REVERSIBLE) {
    if (p >= 0) return ESC_MID_US + (long)(ESC_MAX_US - ESC_MID_US) * p / 100;
    return ESC_MID_US + (long)(ESC_MID_US - ESC_MIN_US) * p / 100;
  }
  if (p <= 0) return ESC_MIN_US;           // нереверсивный ESC: только вперёд
  return ESC_MIN_US + (long)(ESC_MAX_US - ESC_MIN_US) * p / 100;
}
int stopUs() { return ESC_REVERSIBLE ? ESC_MID_US : ESC_MIN_US; }

void motorsSetup() {
  pwmSetup(PIN_ESC_LEFT, 0, PWM_ESC_FREQ);
  pwmSetup(PIN_ESC_RIGHT, 1, PWM_ESC_FREQ);
  pwmWrite(PIN_ESC_LEFT, 0, usToDuty(stopUs()));
  pwmWrite(PIN_ESC_RIGHT, 1, usToDuty(stopUs()));
  Serial.printf("ESC: держу нейтраль %d мс (армирование)...\n", ESC_ARM_MS);
  delay(ESC_ARM_MS);
}
void motorWrite(int side, int p) {         // side: 0 = левый, 1 = правый; p: -100..100
  pwmWrite(side == 0 ? PIN_ESC_LEFT : PIN_ESC_RIGHT, side, usToDuty(powerToUs(p)));
}

#elif defined(DRIVER_PWM_DIR)
void motorsSetup() {
  int outs[] = {PIN_L_IN1, PIN_L_IN2, PIN_R_IN1, PIN_R_IN2, PIN_STBY};
  for (int pin : outs) { pinMode(pin, OUTPUT); digitalWrite(pin, LOW); }
  pwmSetup(PIN_L_PWM, 0, PWM_MOTOR_FREQ);
  pwmSetup(PIN_R_PWM, 1, PWM_MOTOR_FREQ);
  digitalWrite(PIN_STBY, HIGH);            // TB6612: выйти из режима сна
}
void motorWrite(int side, int p) {
  int in1 = side == 0 ? PIN_L_IN1 : PIN_R_IN1;
  int in2 = side == 0 ? PIN_L_IN2 : PIN_R_IN2;
  int pwm = side == 0 ? PIN_L_PWM : PIN_R_PWM;
  digitalWrite(in1, p > 0 ? HIGH : LOW);
  digitalWrite(in2, p < 0 ? HIGH : LOW);
  pwmWrite(pwm, side, (uint32_t)abs(p) * PWM_MAX / 100);
}

#elif defined(DRIVER_DUAL_PWM)
void motorsSetup() {
  pwmSetup(PIN_L_FWD, 0, PWM_MOTOR_FREQ);
  pwmSetup(PIN_L_REV, 1, PWM_MOTOR_FREQ);
  pwmSetup(PIN_R_FWD, 2, PWM_MOTOR_FREQ);
  pwmSetup(PIN_R_REV, 3, PWM_MOTOR_FREQ);
}
void motorWrite(int side, int p) {
  uint32_t duty = (uint32_t)abs(p) * PWM_MAX / 100;
  int fwd = side == 0 ? PIN_L_FWD : PIN_R_FWD, rev = side == 0 ? PIN_L_REV : PIN_R_REV;
  int chF = side == 0 ? 0 : 2, chR = side == 0 ? 1 : 3;
  pwmWrite(fwd, chF, p > 0 ? duty : 0);
  pwmWrite(rev, chR, p < 0 ? duty : 0);
}
#else
#error "Выбери тип контроллера моторов: DRIVER_RC_ESC, DRIVER_PWM_DIR или DRIVER_DUAL_PWM"
#endif

void applyMotors() {
  motorWrite(0, INVERT_LEFT ? -outL : outL);
  motorWrite(1, INVERT_RIGHT ? -outR : outR);
}

int stepTowards(int cur, int target) {
  if (target > cur) return min(cur + RAMP_STEP, target);
  if (target < cur) return max(cur - RAMP_STEP, target);
  return cur;
}

// ---------- Команды ----------
void stopAll() {
  targetL = targetR = 0;
  collectorOn = false;
}

// Разбор одной строки. Возвращает true, если команда понятна.
bool handleLine(String line) {
  line.trim();
  if (line.length() == 0) return false;
  char kind = toupper(line.charAt(0));
  if (kind == 'M') {                       // M,L60,R-40
    int l1 = line.indexOf(",L"), r1 = line.indexOf(",R");
    if (l1 < 0 || r1 < 0) return false;
    int l = line.substring(l1 + 2, r1).toInt();
    int r = line.substring(r1 + 2).toInt();
    targetL = constrain(l, -MAX_POWER, MAX_POWER);
    targetR = constrain(r, -MAX_POWER, MAX_POWER);
  } else if (kind == 'C' && line.length() >= 3) {
    collectorOn = line.charAt(2) == '1';
  } else if (kind == 'A' && line.length() >= 3) {
    alarmOn = line.charAt(2) == '1';
  } else if (kind == 'S' && line.length() == 1) {
    stopAll();
  } else {
    return false;
  }
  lastCmdMs = millis();
  if (failsafe) Serial.println("Команды пошли — failsafe снят");
  failsafe = false;
  return true;
}

void handleText(const char* buf, int len) {
  String line;
  for (int i = 0; i < len; i++) {
    if (buf[i] == '\n') { handleLine(line); line = ""; }
    else if (buf[i] != '\r') line += buf[i];
  }
  if (line.length()) handleLine(line);
}

void sendStatus() {
  char msg[48];
  snprintf(msg, sizeof(msg), "ST,%d,%d,%d,%d,%d\n", outL, outR, collectorOn, alarmOn, failsafe);
  Serial.print(msg);
  if (lastPeerPort) {
    udp.beginPacket(lastPeerIp, lastPeerPort);
    udp.write((const uint8_t*)msg, strlen(msg));
    udp.endPacket();
  }
}

// ---------- setup / loop ----------
void setup() {
  Serial.begin(115200);
  pinMode(PIN_COLLECTOR, OUTPUT); digitalWrite(PIN_COLLECTOR, LOW);
  pinMode(PIN_ALARM, OUTPUT);     digitalWrite(PIN_ALARM, LOW);
  pinMode(PIN_LED, OUTPUT);
  delay(200);
  Serial.println("\n=== CaspianGuard ESP32 ===");
  motorsSetup();
  applyMotors();

  WiFi.mode(WIFI_AP);
  WiFi.softAP(AP_SSID, AP_PASSWORD, AP_CHANNEL);
  WiFi.setSleep(false);                    // без энергосбережения Wi-Fi — меньше задержки
  udp.begin(UDP_PORT);
  Serial.printf("Wi-Fi сеть: %s  адрес: %s  UDP порт: %d\n", AP_SSID,
                WiFi.softAPIP().toString().c_str(), UDP_PORT);
  Serial.println("Жду команды (Wi-Fi или этот USB-порт)...");
  lastCmdMs = millis();
}

void loop() {
  unsigned long now = millis();

  // 1. команды по Wi-Fi (UDP)
  int size = udp.parsePacket();
  if (size > 0) {
    char buf[256];
    int len = udp.read(buf, sizeof(buf) - 1);
    if (len > 0) {
      lastPeerIp = udp.remoteIP();
      lastPeerPort = udp.remotePort();
      handleText(buf, len);
    }
  }

  // 2. команды по USB Serial
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\n') { handleLine(serialBuf); serialBuf = ""; }
    else if (c != '\r' && serialBuf.length() < 64) serialBuf += c;
  }

  // 3. FAILSAFE: нет команд > 1 с -> стоп
  if (!failsafe && now - lastCmdMs > FAILSAFE_MS) {
    failsafe = true;
    stopAll();
    Serial.println("FAILSAFE: нет команд больше 1 секунды — моторы стоп");
  }

  // 4. плавное изменение мощности
  if (now - lastRampMs >= 20) {
    lastRampMs = now;
    outL = stepTowards(outL, targetL);
    outR = stepTowards(outR, targetR);
    applyMotors();
  }

  // 5. сборщик и тревога
  digitalWrite(PIN_COLLECTOR, collectorOn ? HIGH : LOW);
  digitalWrite(PIN_ALARM, (alarmOn && (now / 250) % 2) ? HIGH : LOW);  // тревога мигает

  // 6. встроенный светодиод: часто мигает = тревога, горит = есть команды, редко мигает = ждём
  unsigned long period = alarmOn ? 100 : (failsafe ? 1000 : 0);
  if (period == 0) digitalWrite(PIN_LED, HIGH);
  else if (now - lastLedMs >= period) { lastLedMs = now; ledState = !ledState; digitalWrite(PIN_LED, ledState); }

  // 7. статус
  if (now - lastStatusMs >= 500) {
    lastStatusMs = now;
    sendStatus();
  }
}
