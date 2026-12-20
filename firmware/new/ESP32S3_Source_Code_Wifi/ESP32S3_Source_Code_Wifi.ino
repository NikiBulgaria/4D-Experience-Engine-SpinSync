#include <WiFi.h>
#include "Custom_Esp32_S3.h"
#include <Wire.h>
#include <stdlib.h>
#include "esp_system.h"
#include "driver/gpio.h"

const char* ssid     = "IPhoneNiki135";
const char* password = "zdrkp123";
const int   udpPort  = 4222;

#define HAS_OLED           true
#define OLED_SDA           8
#define OLED_SCL           9
#define OLED_FAST_I2C      true

#define RELAY_ACTIVE_LOW   true
#define MAX_TRACKED_PINS   16
#define DISPLAY_INTERVAL   250

// ---------------------------------------------------------------------------
// FAILSAFE
// If the PC goes silent for this long, every relay is switched OFF, so a
// crashed or unplugged PC cannot leave a motor or a fog machine running.
//
// It used to be 1.5 s, triggered only by "Heartbeat"/"SetRelay". Over WiFi --
// and an iPhone hotspot especially -- a 1.5 s gap in delivery is routine, so
// the relays dropped out mid-show and came back a moment later when the app
// re-sent them, while the app still showed them ON. That was the "relays stop
// and start again" fault. Now ANY packet from the PC keeps the link alive, the
// default is 4 s, and SpinSync sets its own value with "Failsafe <ms>"
// (1000..30000). Every trip is counted and reported back, so a drop-out can
// never again happen silently.
// ---------------------------------------------------------------------------
#define FAILSAFE_DEFAULT_MS 4000
#define FAILSAFE_MIN_MS     1000
#define FAILSAFE_MAX_MS     30000

// WiFi power save. With it on (the ESP32 default) the radio sleeps between
// beacons and the access point holds our packets back, then delivers them in
// bursts hundreds of milliseconds late. Off = a few mA more, and packets arrive
// when they are sent. Leave it false.
#define WIFI_POWER_SAVE    false

// Relay GPIOs driven OFF the moment the board powers up, before WiFi. Without
// this the relay inputs float until the first command arrives, and an
// active-low relay module can click on during boot. List the pins your relays
// are wired to (must match the ESP page in SpinSync); others are harmless.
const int BOOT_RELAY_PINS[] = {38, 39, 6};

#if HAS_OLED
  #include <Adafruit_GFX.h>
  #include <Adafruit_SSD1306.h>
  #define SCREEN_WIDTH  128
  #define SCREEN_HEIGHT 64
  Adafruit_SSD1306 display(SCREEN_WIDTH, SCREEN_HEIGHT, &Wire, -1);
  bool oledOk = false;
#endif

Uduino_Esp32 uduino("ESP32S3_Absolute");

unsigned long lastPacket = 0;          // any datagram from the PC
unsigned long lastDraw = 0;
unsigned long failsafeMs = FAILSAFE_DEFAULT_MS;
bool linkActive = false;

// Reported in every "Ping" reply (see SendStatus) so the app can tell exactly
// what happened: the board rebooted (new boot id, and why), the failsafe
// tripped, or WiFi dropped.
uint32_t bootId = 0;
uint32_t failsafeTrips = 0;
volatile uint32_t wifiDrops = 0;
volatile bool wifiUp = false;
esp_reset_reason_t bootReason = ESP_RST_UNKNOWN;
bool statusAware = false;   // the PC has asked for status (SpinSync, not Unity)
bool tripPending = false;   // tripped since the PC last heard about it
bool statusDue = false;     // send a status line at the end of this loop

int  trackedPins[MAX_TRACKED_PINS];
bool trackedState[MAX_TRACKED_PINS];
bool trackedReady[MAX_TRACKED_PINS];
int  trackedCount = 0;

int rejectedPin = -1;
unsigned long rejectedAt = 0;

char lastFrame[224] = "";

bool pinAllowed(int pin) {
  if (pin < 0 || pin > 48) return false;
  if (pin >= 22 && pin <= 25) return false;
  if (pin >= 26 && pin <= 37) return false;
  if (pin == 19 || pin == 20) return false;
  if (pin == 43 || pin == 44) return false;
#if HAS_OLED
  if (pin == OLED_SDA || pin == OLED_SCL) return false;
#endif
  return true;
}

int relayLevel(int state) {
#if RELAY_ACTIVE_LOW
  return (state == 1) ? LOW : HIGH;
#else
  return (state == 1) ? HIGH : LOW;
#endif
}

const char* resetReasonName(esp_reset_reason_t r) {
  switch (r) {
    case ESP_RST_POWERON:   return "POWERON";
    case ESP_RST_EXT:       return "EXT";
    case ESP_RST_SW:        return "SW";
    case ESP_RST_PANIC:     return "PANIC";
    case ESP_RST_INT_WDT:   return "INT_WDT";
    case ESP_RST_TASK_WDT:  return "TASK_WDT";
    case ESP_RST_WDT:       return "WDT";
    case ESP_RST_DEEPSLEEP: return "DEEPSLEEP";
    case ESP_RST_BROWNOUT:  return "BROWNOUT";
    case ESP_RST_SDIO:      return "SDIO";
    default:                return "OTHER";
  }
}

int trackIndex(int pin) {
  for (int i = 0; i < trackedCount; i++) {
    if (trackedPins[i] == pin) return i;
  }
  if (trackedCount >= MAX_TRACKED_PINS) return -1;
  trackedPins[trackedCount] = pin;
  trackedState[trackedCount] = false;
  trackedReady[trackedCount] = false;
  trackedCount++;
  return trackedCount - 1;
}

// Drive one tracked pin. The first time, the output level is latched BEFORE
// the driver is enabled, so an active-low relay never sees a LOW glitch (= ON)
// while the pin is being set up; after that it is a plain write. pinMode() is
// no longer called on every command.
void drivePin(int idx, int state) {
  int pin = trackedPins[idx];
  int level = relayLevel(state);
  if (!trackedReady[idx]) {
    gpio_set_level((gpio_num_t)pin, level);
    pinMode(pin, OUTPUT);
    trackedReady[idx] = true;
  }
  digitalWrite(pin, level);
  trackedState[idx] = (state == 1);
}

void applyRelay(int pin, int state) {
  int idx = trackIndex(pin);
  if (idx < 0) return;
  drivePin(idx, state);
}

void shutdownAllRelays() {
  for (int i = 0; i < trackedCount; i++) {
    drivePin(i, 0);
  }
}

void showStatus(const char* line1, const char* line2 = "", const char* line3 = "") {
  Serial.printf("[STATUS] %s | %s | %s\n", line1, line2, line3);
#if HAS_OLED
  if (!oledOk) return;
  display.clearDisplay();
  display.setTextSize(1);
  display.setTextColor(WHITE);
  display.setCursor(0, 0);  display.println(line1);
  display.setCursor(0, 16); display.println(line2);
  display.setCursor(0, 32); display.println(line3);
  display.display();
#endif
}

// "uduinoPing b=<boot id> up=<ms> rst=<reason> fs=<trips> wd=<wifi drops>
//  to=<failsafe ms> rl=<pin>:<0|1>,..."
// Older SpinSync builds only look for the word "uduinoPing", so the extra
// fields are invisible to them.
void SendStatus() {
  char line[200];
  int n = snprintf(line, sizeof(line),
                   "uduinoPing b=%08lx up=%lu rst=%s fs=%lu wd=%lu to=%lu rl=",
                   (unsigned long)bootId, (unsigned long)millis(),
                   resetReasonName(bootReason), (unsigned long)failsafeTrips,
                   (unsigned long)wifiDrops, (unsigned long)failsafeMs);
  for (int i = 0; i < trackedCount && n > 0 && n < (int)sizeof(line) - 8; i++) {
    n += snprintf(line + n, sizeof(line) - n, "%s%d:%d", i ? "," : "",
                  trackedPins[i], trackedState[i] ? 1 : 0);
  }
  if (trackedCount == 0 && n > 0 && n < (int)sizeof(line) - 2) {
    snprintf(line + n, sizeof(line) - n, "-");
  }
  uduino.println(line);
}

void OnPacket() {
  lastPacket = millis();
  if (!linkActive) {
    linkActive = true;
    // Back after a failsafe trip: tell the app straight away so it re-sends
    // every relay within milliseconds instead of on its next refresh.
    if (tripPending && statusAware) statusDue = true;
  }
}

void OnHeartbeat() {
  // nothing to do: every packet already feeds the failsafe (OnPacket)
}

void OnPing() {
  statusAware = true;
  tripPending = false;
  SendStatus();
}

void OnFailsafe() {
  char* msArg = uduino.next();
  if (msArg == NULL) return;
  long ms = atol(msArg);
  if (ms < FAILSAFE_MIN_MS) ms = FAILSAFE_MIN_MS;
  if (ms > FAILSAFE_MAX_MS) ms = FAILSAFE_MAX_MS;
  failsafeMs = (unsigned long)ms;
  statusAware = true;
}

void OnSetRelay() {
  char* pinArg = uduino.next();
  if (pinArg == NULL) return;

  char* stateArg = uduino.next();
  if (stateArg == NULL) return;

  int pin   = atoi(pinArg);
  int state = atoi(stateArg) ? 1 : 0;

  if (!pinAllowed(pin)) {
    rejectedPin = pin;
    rejectedAt = millis();
    Serial.printf("REJECTED GPIO %d reserved on ESP32-S3\n", pin);
    return;
  }

  applyRelay(pin, state);
}

void OnAllOff() {
  shutdownAllRelays();
}

void CheckConnectionHealth() {
  if (linkActive && millis() - lastPacket > failsafeMs) {
    shutdownAllRelays();
    linkActive = false;
    failsafeTrips++;
    tripPending = true;
    Serial.printf("FAILSAFE: nothing from the PC for %lu ms, relays OFF "
                  "(trip #%lu, WiFi %s)\n", failsafeMs,
                  (unsigned long)failsafeTrips, wifiUp ? "up" : "DOWN");
  }
}

void OnWiFiEvent(WiFiEvent_t event) {
  switch (event) {
    case ARDUINO_EVENT_WIFI_STA_GOT_IP:
      wifiUp = true;
      break;
    case ARDUINO_EVENT_WIFI_STA_DISCONNECTED:
      if (wifiUp) wifiDrops = wifiDrops + 1;
      wifiUp = false;
      break;
    default:
      break;
  }
}

void BuildFrame(char* out, size_t size) {
  bool wifiOk = (WiFi.status() == WL_CONNECTED);

  if (rejectedPin >= 0 && millis() - rejectedAt < 8000) {
    snprintf(out, size, "BAD PIN %d\nreserved on S3\ncheck relay wiring\nuse 4-7 10-18 38-42",
             rejectedPin);
    return;
  }

  char relays[64];
  relays[0] = '\0';
  for (int i = 0; i < trackedCount && i < 4; i++) {
    char one[16];
    snprintf(one, sizeof(one), "%d:%s ", trackedPins[i],
             trackedState[i] ? "ON" : "off");
    strncat(relays, one, sizeof(relays) - strlen(relays) - 1);
  }
  if (trackedCount == 0) strncpy(relays, "none", sizeof(relays));

  snprintf(out, size, "STATUS: %s\n--------------------\nIP:  %s\nPC:  %s\n%s\n%s\nTrips:%lu Net:%lu %s",
           wifiOk ? "ONLINE" : "WiFi LOST",
           WiFi.localIP().toString().c_str(),
           uduino.hasRemote() ? uduino.getRemote().toString().c_str() : "-",
           linkActive ? "Link: ACTIVE" : "Link: WAITING",
           relays,
           (unsigned long)failsafeTrips, (unsigned long)wifiDrops,
           resetReasonName(bootReason));
}

void UpdateDisplay() {
#if HAS_OLED
  if (!oledOk) return;

  char frame[224];
  BuildFrame(frame, sizeof(frame));
  if (strcmp(frame, lastFrame) == 0) return;
  strncpy(lastFrame, frame, sizeof(lastFrame) - 1);
  lastFrame[sizeof(lastFrame) - 1] = '\0';

  display.clearDisplay();
  display.setTextSize(1);
  display.setTextColor(WHITE);
  display.setCursor(0, 0);
  display.println(frame);
  display.display();
#else
  static unsigned long lastPrint = 0;
  if (millis() - lastPrint > 5000) {
    lastPrint = millis();
    Serial.printf("[LOOP] WiFi:%s | Link:%s | IP:%s | trips:%lu | wifi drops:%lu\n",
      WiFi.status() == WL_CONNECTED ? "OK" : "LOST",
      linkActive ? "ACTIVE" : "WAITING",
      WiFi.localIP().toString().c_str(),
      (unsigned long)failsafeTrips, (unsigned long)wifiDrops);
  }
#endif
}

void setup() {
  // Relays OFF first, before anything that can take time.
  for (size_t i = 0; i < sizeof(BOOT_RELAY_PINS) / sizeof(BOOT_RELAY_PINS[0]); i++) {
    int pin = BOOT_RELAY_PINS[i];
    if (!pinAllowed(pin)) continue;
    int idx = trackIndex(pin);
    if (idx >= 0) drivePin(idx, 0);
  }

  bootReason = esp_reset_reason();
  bootId = esp_random();

  Serial.begin(115200);
  delay(200);
  Serial.println("\n\n=== ESP32-S3 Uduino Booting ===");
  Serial.printf("Reset reason: %s\n", resetReasonName(bootReason));
  if (bootReason == ESP_RST_BROWNOUT) {
    Serial.println("!!! The last reset was a BROWNOUT: the supply dipped. Give "
                   "the relay board its own 5 V supply, join the grounds, and "
                   "put 470 uF+ across the relay supply.");
  }

#if HAS_OLED
  Wire.begin(OLED_SDA, OLED_SCL);
  #if OLED_FAST_I2C
    Wire.setClock(400000);
  #endif
  oledOk = display.begin(SSD1306_SWITCHCAPVCC, 0x3C);
  // Bound every I2C transfer (after begin(), which may re-initialise the
  // bus): a display disturbed by relay switching noise must not be able to
  // stall the loop that reads the network.
  Wire.setTimeOut(20);
  if (!oledOk) {
    Serial.println("OLED not found, continuing without display");
  }
#endif

  showStatus(">> BOOTING <<", "Connecting WiFi...", ssid);

  WiFi.onEvent(OnWiFiEvent);
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(WIFI_POWER_SAVE);
  WiFi.setAutoReconnect(true);
  WiFi.begin(ssid, password);

  Serial.print("Connecting to WiFi");
  unsigned long startAttempt = millis();
  while (WiFi.status() != WL_CONNECTED) {
    delay(250);
    Serial.print(".");

    unsigned long elapsed = (millis() - startAttempt) / 1000;
    if (elapsed < 5)        showStatus("Searching...", ssid);
    else if (elapsed < 15)  showStatus("Waiting...", "Is hotspot on?", ssid);
    else                    showStatus("Still searching...", "Check password", ssid);
  }
  wifiUp = true;
  // Re-apply after association: some core versions reset it on connect.
  WiFi.setSleep(WIFI_POWER_SAVE);

  String ipStr = WiFi.localIP().toString();
  Serial.println("\nConnected! IP: " + ipStr);
  showStatus("CONNECTED!", ipStr.c_str(), "Starting UDP...");

  uduino.startUDP(udpPort);
  uduino.setPacketHook(OnPacket);

  uduino.addCommand("SetRelay",  OnSetRelay);
  uduino.addCommand("Heartbeat", OnHeartbeat);
  uduino.addCommand("Ping",      OnPing);
  uduino.addCommand("Status",    OnPing);
  uduino.addCommand("AllOff",    OnAllOff);
  uduino.addCommand("Failsafe",  OnFailsafe);

  lastPacket = millis();
  showStatus("READY", ipStr.c_str(), "Waiting for app");
  Serial.printf("UDP listening on port %d, failsafe %lu ms, WiFi power save %s\n",
                udpPort, failsafeMs, WIFI_POWER_SAVE ? "ON" : "off");
  lastFrame[0] = '\0';
}

void loop() {
  uduino.update();
  CheckConnectionHealth();

  if (statusDue) {
    statusDue = false;
    tripPending = false;
    SendStatus();
  }

  if (millis() - lastDraw > DISPLAY_INTERVAL) {
    lastDraw = millis();
    UpdateDisplay();
    uduino.update();          // read anything that arrived while drawing
  }
}
