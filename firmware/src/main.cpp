// Linino Matrix Clock - ATmega32u4 firmware
//
// The MCU is a fast, dumb display engine: Linux (AR9331) renders every frame
// and streams it over Serial1 (/dev/ttyATH0). The same protocol is accepted on
// the USB CDC port, so the display can be driven straight from a PC.
// If no frame arrives for FALLBACK_MS the MCU shows its own clock (time kept
// from the last TIME sync) so the display never freezes.
//
// Packet: A5 5A <cmd> <len> <payload...> <crc8(cmd,len,payload)>
#include <Arduino.h>
#include <SPI.h>
#include <avr/pgmspace.h>

#ifndef MC_MODULES
#define MC_MODULES 4
#endif
#ifndef MC_CS_PIN
#define MC_CS_PIN 10
#endif
#ifndef MC_LINK_BAUD
#define MC_LINK_BAUD 230400
#endif
#ifndef MC_LDR_PIN
#define MC_LDR_PIN A0
#endif
#ifndef MC_BUZZER_PIN
#define MC_BUZZER_PIN 5    // optional piezo buzzer (passive or active) to GND
#endif
#ifndef MC_DIN_ON_RIGHT
#define MC_DIN_ON_RIGHT 1  // chain position 0 (next to DIN) is the rightmost module
#endif
#ifndef MC_DIG_ROWS
#define MC_DIG_ROWS 1      // MAX7219 digit register = row (else = column)
#endif
#ifndef MC_REV_COLS
#define MC_REV_COLS 1
#endif
#ifndef MC_REV_ROWS
#define MC_REV_ROWS 0
#endif

#define FW_VERSION 2
#define WIDTH (MC_MODULES * 8)
#define FALLBACK_MS 3000UL

enum {
  CMD_FRAME = 0x01,   // payload: WIDTH bytes, one per column (bit0 = top row)
  CMD_BRIGHT = 0x02,  // payload: 1 byte 0..15
  CMD_TIME = 0x03,    // payload: uint32 LE seconds since local midnight
  CMD_PING = 0x04,    // reply CMD_STATUS
  CMD_TEST = 0x05,    // payload: 1 byte pattern id
  CMD_POWER = 0x06,   // payload: 1 byte 0=off 1=on
  CMD_BUZZ = 0x07,    // payload: uint16 LE frequency Hz (0 = silence), uint16 LE duration ms
  CMD_STATUS = 0x84,
};

// ------------------------------------------------------------------ display
static uint8_t fb[WIDTH];
static uint8_t brightness = 4;
// MAX7219 bus. Default: hardware SPI (DIN -> MOSI, CLK -> SCK). Define both
// MC_DIN_PIN and MC_CLK_PIN to bit-bang on any pins instead (e.g. D11/D13 on
// an Uno-style expansion board, where those are not the 32u4's SPI pins).
#if defined(MC_DIN_PIN) && defined(MC_CLK_PIN)
#define MC_SOFT_SPI 1
static volatile uint8_t *dinOut, *clkOut;
static uint8_t dinMask, clkMask;

static void busBegin() {
  pinMode(MC_DIN_PIN, OUTPUT);
  pinMode(MC_CLK_PIN, OUTPUT);
  digitalWrite(MC_CLK_PIN, LOW);
  dinOut = portOutputRegister(digitalPinToPort(MC_DIN_PIN));
  clkOut = portOutputRegister(digitalPinToPort(MC_CLK_PIN));
  dinMask = digitalPinToBitMask(MC_DIN_PIN);
  clkMask = digitalPinToBitMask(MC_CLK_PIN);
}
static inline void busStart() { digitalWrite(MC_CS_PIN, LOW); }
static inline void busEnd() { digitalWrite(MC_CS_PIN, HIGH); }
// ~1 MHz with direct port writes; interrupts stay on so Serial1 keeps receiving
static void busByte(uint8_t b) {
  for (uint8_t i = 0; i < 8; i++) {
    uint8_t sreg = SREG;
    cli();
    if (b & 0x80) *dinOut |= dinMask; else *dinOut &= ~dinMask;
    SREG = sreg;
    b <<= 1;
    sreg = SREG;
    cli();
    *clkOut |= clkMask;   // MAX7219 samples DIN on the rising edge
    *clkOut &= ~clkMask;
    SREG = sreg;
  }
}
#else
#define MC_SOFT_SPI 0
#ifndef MC_SPI_HZ
#define MC_SPI_HZ 1000000UL
#endif
static const SPISettings spiCfg(MC_SPI_HZ, MSBFIRST, SPI_MODE0);
static void busBegin() { SPI.begin(); }
static inline void busStart() { SPI.beginTransaction(spiCfg); digitalWrite(MC_CS_PIN, LOW); }
static inline void busEnd() { digitalWrite(MC_CS_PIN, HIGH); SPI.endTransaction(); }
static inline void busByte(uint8_t b) { SPI.transfer(b); }
#endif

static void maxWriteAll(uint8_t reg, uint8_t val) {
  busStart();
  for (uint8_t i = 0; i < MC_MODULES; i++) {
    busByte(reg);
    busByte(val);
  }
  busEnd();
}

static void maxInit() {
  maxWriteAll(0x0F, 0);           // display test off
  maxWriteAll(0x09, 0);           // no BCD decode
  maxWriteAll(0x0B, 7);           // scan all 8 digits
  maxWriteAll(0x0A, brightness);  // intensity
  maxWriteAll(0x0C, 1);           // normal operation
}

// Byte for MAX7219 register `reg` (0..7) of logical module `m` (0 = leftmost)
static uint8_t moduleByte(uint8_t m, uint8_t reg) {
  uint8_t out = 0;
  const uint8_t *col = fb + m * 8;
#if MC_DIG_ROWS
  uint8_t row = MC_REV_ROWS ? 7 - reg : reg;
  for (uint8_t c = 0; c < 8; c++)
    if (col[c] & (1 << row)) out |= 1 << (MC_REV_COLS ? c : 7 - c);
#else
  uint8_t c = MC_REV_COLS ? 7 - reg : reg;
  uint8_t v = col[c];
  for (uint8_t r = 0; r < 8; r++)
    if (v & (1 << r)) out |= 1 << (MC_REV_ROWS ? 7 - r : r);
#endif
  return out;
}

static void show() {
  for (uint8_t reg = 0; reg < 8; reg++) {
    busStart();
    // the first word shifted out ends up in the module farthest from DIN
    for (int8_t chain = MC_MODULES - 1; chain >= 0; chain--) {
      uint8_t m = MC_DIN_ON_RIGHT ? (MC_MODULES - 1 - chain) : chain;
      busByte(reg + 1);
      busByte(moduleByte(m, reg));
    }
    busEnd();
  }
}

// ------------------------------------------------------------------ fallback clock
// 5x7 digits, column-major, bit0 = top (same glyphs as the Linux font)
static const uint8_t DIGITS[10][5] PROGMEM = {
  {0x3E, 0x51, 0x49, 0x45, 0x3E}, {0x00, 0x42, 0x7F, 0x40, 0x00}, {0x42, 0x61, 0x51, 0x49, 0x46},
  {0x21, 0x41, 0x45, 0x4B, 0x31}, {0x18, 0x14, 0x12, 0x7F, 0x10}, {0x27, 0x45, 0x45, 0x45, 0x39},
  {0x3C, 0x4A, 0x49, 0x49, 0x30}, {0x01, 0x71, 0x09, 0x05, 0x03}, {0x36, 0x49, 0x49, 0x49, 0x36},
  {0x06, 0x49, 0x49, 0x29, 0x1E},
};

static bool timeKnown = false;
static uint32_t timeBase = 0;       // seconds since midnight at timeSyncMs
static unsigned long timeSyncMs = 0;

static void drawDigit(uint8_t x, uint8_t d) {
  for (uint8_t i = 0; i < 5 && x + i < WIDTH; i++) fb[x + i] = pgm_read_byte(&DIGITS[d][i]);
}

static void renderFallback(unsigned long now) {
  memset(fb, 0, sizeof(fb));
  if (!timeKnown) {
    // "waiting for Linux" scanner
    uint8_t pos = (now / 60) % (2 * WIDTH - 2);
    if (pos >= WIDTH) pos = 2 * WIDTH - 2 - pos;
    fb[pos] = 0x18;
    return;
  }
  uint32_t s = (timeBase + (now - timeSyncMs) / 1000UL) % 86400UL;
  uint8_t h = s / 3600, m = (s / 60) % 60;
  // layout matches the Linux clock screen: [d][1][d][2][:][2][d][1][d], centred
  uint8_t x = (WIDTH - 27) / 2;
  drawDigit(x, h / 10); drawDigit(x + 6, h % 10);
  if ((now - timeSyncMs) % 1000 < 500) fb[x + 13] = 0x14;  // colon
  drawDigit(x + 16, m / 10); drawDigit(x + 22, m % 10);
  uint8_t bar = (uint8_t)((s % 60) * WIDTH / 60);
  for (uint8_t i = 0; i < bar; i++) fb[i] |= 0x80;          // seconds bar on the bottom row
}

static void testPattern(uint8_t id) {
  memset(fb, 0, sizeof(fb));
  if (id == 0) {          // module numbers 1 2 3 4 from the left (mirroring shows up in the digits)
    for (uint8_t m = 0; m < MC_MODULES; m++) drawDigit(m * 8 + 2, (m + 1) % 10);
  } else if (id == 1) {   // all on
    memset(fb, 0xFF, sizeof(fb));
  } else {                // checkerboard
    for (uint8_t x = 0; x < WIDTH; x++) fb[x] = (x & 1) ? 0xAA : 0x55;
  }
}

// ------------------------------------------------------------------ protocol
static uint8_t crc8(uint8_t crc, uint8_t b) {
  crc ^= b;
  for (uint8_t i = 0; i < 8; i++) crc = (crc & 0x80) ? (crc << 1) ^ 0x07 : crc << 1;
  return crc;
}

static unsigned long lastFrameMs = 0;
static unsigned long lastInitMs = 0;
static uint32_t framesRx = 0;
static uint16_t crcErrors = 0;
static bool testActive = false;

struct Parser {
  Stream *io;
  uint8_t state, cmd, len, idx, crc;
  uint8_t buf[WIDTH > 8 ? WIDTH : 8];
};

static void sendStatus(Stream *io) {
  uint16_t ldr = analogRead(MC_LDR_PIN);
  uint32_t up = millis() / 1000;
  uint8_t p[12] = {FW_VERSION, MC_MODULES, (uint8_t)ldr, (uint8_t)(ldr >> 8),
                   (uint8_t)framesRx, (uint8_t)(framesRx >> 8), (uint8_t)(framesRx >> 16), (uint8_t)(framesRx >> 24),
                   (uint8_t)crcErrors, (uint8_t)(crcErrors >> 8), (uint8_t)up, (uint8_t)(up >> 8)};
  uint8_t crc = crc8(crc8(0, CMD_STATUS), sizeof(p));
  io->write(0xA5); io->write(0x5A); io->write(CMD_STATUS); io->write((uint8_t)sizeof(p));
  for (uint8_t i = 0; i < sizeof(p); i++) { io->write(p[i]); crc = crc8(crc, p[i]); }
  io->write(crc);
}

static void handle(Parser &p) {
  unsigned long now = millis();
  switch (p.cmd) {
    case CMD_FRAME:
      if (p.len == WIDTH) {
        memcpy(fb, p.buf, WIDTH);
        show();
        lastFrameMs = now;
        framesRx++;
        testActive = false;
      }
      break;
    case CMD_BRIGHT:
      if (p.len == 1) { brightness = p.buf[0] & 0x0F; maxWriteAll(0x0A, brightness); }
      break;
    case CMD_TIME:
      if (p.len == 4) {
        timeBase = (uint32_t)p.buf[0] | ((uint32_t)p.buf[1] << 8) | ((uint32_t)p.buf[2] << 16) | ((uint32_t)p.buf[3] << 24);
        timeSyncMs = now;
        timeKnown = true;
      }
      break;
    case CMD_PING:
      sendStatus(p.io);
      break;
    case CMD_TEST:
      testPattern(p.len ? p.buf[0] : 0);
      show();
      lastFrameMs = now;
      testActive = true;
      break;
    case CMD_POWER:
      if (p.len == 1) maxWriteAll(0x0C, p.buf[0] ? 1 : 0);
      break;
    case CMD_BUZZ:
      if (p.len == 4) {
        uint16_t hz = p.buf[0] | (p.buf[1] << 8), ms = p.buf[2] | (p.buf[3] << 8);
        if (hz && ms) tone(MC_BUZZER_PIN, hz, ms); else noTone(MC_BUZZER_PIN);
      }
      break;
  }
}

static void feed(Parser &p) {
  while (p.io->available()) {
    uint8_t b = p.io->read();
    switch (p.state) {
      case 0: p.state = (b == 0xA5) ? 1 : 0; break;
      case 1: p.state = (b == 0x5A) ? 2 : (b == 0xA5 ? 1 : 0); break;
      case 2: p.cmd = b; p.crc = crc8(0, b); p.state = 3; break;
      case 3:
        p.len = b; p.idx = 0; p.crc = crc8(p.crc, b);
        p.state = (b > sizeof(p.buf)) ? 0 : (b ? 4 : 5);
        break;
      case 4:
        p.buf[p.idx++] = b; p.crc = crc8(p.crc, b);
        if (p.idx >= p.len) p.state = 5;
        break;
      case 5:
        if (b == p.crc) handle(p); else crcErrors++;
        p.state = 0;
        break;
    }
  }
}

static Parser linkParser = {&Serial1};
static Parser usbParser = {&Serial};

// ------------------------------------------------------------------ main
void setup() {
  pinMode(MC_CS_PIN, OUTPUT);
  digitalWrite(MC_CS_PIN, HIGH);
  busBegin();
  delay(50);  // let the MAX7219s finish their power-on reset
  maxInit();
  memset(fb, 0, sizeof(fb));
  show();
  Serial1.begin(MC_LINK_BAUD);
  Serial.begin(115200);
}

void loop() {
  feed(linkParser);
  feed(usbParser);
  unsigned long now = millis();

  // MAX7219s can latch garbage on power glitches or noisy wiring - re-init and redraw often
  if (now - lastInitMs > 2000UL) {
    lastInitMs = now;
    maxInit();
    show();
  }

  static unsigned long lastFallback = 0;
  if (!testActive && now - lastFrameMs > FALLBACK_MS && now - lastFallback > 50) {
    lastFallback = now;
    renderFallback(now);
    show();
  }
}
