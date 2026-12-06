// Linino Matrix Clock - ATmega32u4 firmware
//
// Linux (AR9331) decides WHAT to show and streams it over Serial1
// (/dev/ttyATH0); the same protocol is accepted on the USB CDC port, so the
// display can be driven straight from a PC.
//
// Since v3 the MCU is also a small rendering engine:
//  * 8-level grayscale: three bit planes are shown for 1:2:4 time slots
//    (a timer interrupt swaps them ~140 times a second). The MAX7219 itself is
//    one-bit; the eye averages the planes into levels.
//  * every pixel fades in / out at a set rate (soft blinking colon, afterglow)
//  * screen transitions and digit rolls are animated here at the plane rate
//    (~140 fps) with sub-pixel motion
//  * smooth scrolling: Linux sends a window of text columns plus a speed and
//    the MCU moves it with sub-pixel precision between updates
// Since v4 it also plays sound on D6 (OC4D): 10-bit PWM at 47 kHz from the
// 48 MHz PLL, fed with 8-bit mu-law samples streamed from Linux at ~11 kHz
// (pre-recorded speech) or with a built-in sine generator (time signal).
// Put an RC low-pass filter and a small amplifier (e.g. PAM8403) before the speaker.
// If nothing arrives for FALLBACK_MS the MCU shows its own clock (time kept
// from the last TIME sync) so the display never freezes.
//
// Packet: A5 5A <cmd> <len> <payload...> <crc8(cmd,len,payload)>
#include <Arduino.h>
#include <SPI.h>
#include <avr/interrupt.h>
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

#define FW_VERSION 4
#define WIDTH (MC_MODULES * 8)
#define NPIX (WIDTH * 8)
#define FALLBACK_MS 3000UL
#define SCROLL_MAX 64      // columns in a scroll window

#if NPIX / 2 > 255
#error "MC_MODULES > 7: a grayscale frame no longer fits in one packet"
#endif

enum {
  CMD_FRAME = 0x01,   // WIDTH bytes, one per column (bit0 = top row); shown as full on / off
  CMD_BRIGHT = 0x02,  // 1 byte 0..15
  CMD_TIME = 0x03,    // uint32 LE seconds since local midnight
  CMD_PING = 0x04,    // reply CMD_STATUS
  CMD_TEST = 0x05,    // 1 byte pattern id (0 module order, 1 all on, 2 checker, 3 gray ramp)
  CMD_POWER = 0x06,   // 1 byte 0=off 1=on
  CMD_BUZZ = 0x07,    // uint16 LE frequency Hz (0 = silence), uint16 LE duration ms
  CMD_GRAY = 0x08,    // NPIX/2 bytes: 4 bits per pixel, column x -> bytes 4x..4x+3, low nibble = even row
  CMD_FX = 0x09,      // u8 grayscale on, u16 fade-in ms, u16 fade-out ms, u16 base slot us,
                      //   u8 flags (bit0 = sub-pixel scrolling)
  CMD_TRANS = 0x0A,   // u8 effect, u16 ms, u8 row mask, [MC_MODULES bytes column mask]
                      //   animate from what is on the panel now to the content that follows
  CMD_SCROLL = 0x0B,  // i16 speed (px/s * 16), u16 offset (1/256 px), up to SCROLL_MAX columns
                      //   screen column x shows window column x + offset/256 + speed * t
  CMD_AUDIO = 0x0C,   // mu-law samples for the speaker (11027 Hz); empty payload = stop now
  CMD_TONE = 0x0D,    // u16 Hz (0 = stop), u16 ms, u8 volume 0..255, u8 flags (bit0 = fade out)
  CMD_STATUS = 0x84,
};

enum { FX_NONE, FX_FADE, FX_SLIDE_UP, FX_SLIDE_DOWN, FX_PUSH_LEFT, FX_DISSOLVE, FX_SCAN,
       FX_GRAVITY, FX_CRT, FX_CURTAIN, FX_COUNT };

// ------------------------------------------------------------------ MAX7219 bus
// Default: hardware SPI (DIN -> MOSI, CLK -> SCK). Define both MC_DIN_PIN and
// MC_CLK_PIN to bit-bang on any pins instead (e.g. D11/D13 on an Uno-style
// expansion board, where those are not the 32u4's SPI pins).
#if defined(MC_DIN_PIN) && defined(MC_CLK_PIN)
static volatile uint8_t *dinPin, *clkPin, *csPin;
static uint8_t dinMask, clkMask, csMask;
static uint8_t dinHigh = 0;

static void busBegin() {
  pinMode(MC_DIN_PIN, OUTPUT);
  pinMode(MC_CLK_PIN, OUTPUT);
  digitalWrite(MC_DIN_PIN, LOW);
  digitalWrite(MC_CLK_PIN, LOW);
  // writing a 1 to PINx toggles the pin in one instruction: atomic, so the
  // USB / tone interrupts that touch the same ports are never disturbed
  dinPin = portInputRegister(digitalPinToPort(MC_DIN_PIN));
  clkPin = portInputRegister(digitalPinToPort(MC_CLK_PIN));
  dinMask = digitalPinToBitMask(MC_DIN_PIN);
  clkMask = digitalPinToBitMask(MC_CLK_PIN);
  csPin = portInputRegister(digitalPinToPort(MC_CS_PIN));
  csMask = digitalPinToBitMask(MC_CS_PIN);
}
// CS idles high (set in setup); every toggle is a single atomic PINx write
static inline void busStart() { *csPin = csMask; }
static inline void busEnd() { *csPin = csMask; }
// ~1.5 MHz; interrupts stay on so Serial1 keeps receiving
static void busBytes(const uint8_t *b, uint8_t n) {
  volatile uint8_t *dp = dinPin, *cp = clkPin;
  const uint8_t dm = dinMask, cm = clkMask;
  uint8_t hi = dinHigh;
  while (n--) {
    uint8_t v = *b++;
    for (uint8_t i = 0; i < 8; i++) {
      uint8_t bit = v >> 7;
      if (bit != hi) { *dp = dm; hi = bit; }
      v <<= 1;
      *cp = cm;          // rising edge: the MAX7219 samples DIN
      __asm__ __volatile__("nop\n\tnop\n\t");
      *cp = cm;
    }
  }
  dinHigh = hi;
}
static void busByte(uint8_t b) { busBytes(&b, 1); }
#else
#ifndef MC_SPI_HZ
#define MC_SPI_HZ 1000000UL
#endif
static const SPISettings spiCfg(MC_SPI_HZ, MSBFIRST, SPI_MODE0);
static void busBegin() { SPI.begin(); }
static inline void busStart() { SPI.beginTransaction(spiCfg); digitalWrite(MC_CS_PIN, LOW); }
static inline void busEnd() { digitalWrite(MC_CS_PIN, HIGH); SPI.endTransaction(); }
static inline void busByte(uint8_t b) { SPI.transfer(b); }
static void busBytes(const uint8_t *b, uint8_t n) { while (n--) SPI.transfer(*b++); }
#endif

static void maxWriteAll(uint8_t reg, uint8_t val) {
  busStart();
  for (uint8_t i = 0; i < MC_MODULES; i++) {
    busByte(reg);
    busByte(val);
  }
  busEnd();
}

static volatile uint8_t brightness = 4;
static volatile uint8_t powerOn = 1;

static void maxInit() {
  maxWriteAll(0x0F, 0);           // display test off
  maxWriteAll(0x09, 0);           // no BCD decode
  maxWriteAll(0x0B, 7);           // scan all 8 digits
  maxWriteAll(0x0A, brightness);  // intensity
  maxWriteAll(0x0C, powerOn);     // normal operation / shutdown
}

// ------------------------------------------------------------------ bit planes
// planes[buffer][plane][digit register][chain position]; chain position 0 is next to DIN.
// The ISR shows planes[front] while loop() builds the other buffer.
static uint8_t planes[2][3][8][MC_MODULES];
static uint8_t latched[8][MC_MODULES];          // what each MAX7219 register holds now
static volatile uint8_t front = 0;
static volatile uint8_t backReady = 0;
static volatile uint8_t ctlPending = 0;         // CTL_* requests for the ISR (it owns the bus)
static volatile uint16_t slotTicks = 250;       // base slot in 4 us timer ticks
enum { CTL_INIT = 1, CTL_BRIGHT = 2, CTL_POWER = 4 };

// one display cycle = 7 base slots: plane 2 is split in two halves so the
// brightest plane comes back twice per cycle (less flicker than 1-2-4 in a row)
static const uint8_t SLOT_PLANE[4] = {2, 0, 2, 1};
static const uint8_t SLOT_LEN[4] = {2, 1, 2, 2};

static void writePlane(const uint8_t (*pl)[MC_MODULES], bool force) {
  for (uint8_t reg = 0; reg < 8; reg++) {
    if (!force && memcmp(pl[reg], latched[reg], MC_MODULES) == 0) continue;
    // the first word shifted out ends up in the module farthest from DIN
    uint8_t words[2 * MC_MODULES];
    for (uint8_t i = 0; i < MC_MODULES; i++) {
      words[2 * i] = reg + 1;
      words[2 * i + 1] = pl[reg][MC_MODULES - 1 - i];
    }
    busStart();
    busBytes(words, sizeof(words));
    busEnd();
    memcpy(latched[reg], pl[reg], MC_MODULES);
  }
}

// Nested interrupts on: Serial1 at 250 kbaud must never wait for a plane write.
ISR(TIMER1_COMPA_vect, ISR_NOBLOCK) {
  static volatile uint8_t busy = 0;
  static uint8_t slot = 0;
  if (busy) return;
  busy = 1;
  slot = (slot + 1) & 3;
  OCR1A = slotTicks * SLOT_LEN[slot] - 1;
  if (slot == 0 && backReady) { front ^= 1; backReady = 0; }
  uint8_t sreg = SREG;
  cli();
  uint8_t ctl = ctlPending;
  ctlPending = 0;
  SREG = sreg;
  if (ctl & CTL_INIT) maxInit();
  else {
    if (ctl & CTL_BRIGHT) maxWriteAll(0x0A, brightness);
    if (ctl & CTL_POWER) maxWriteAll(0x0C, powerOn);
  }
  writePlane(planes[front][SLOT_PLANE[slot]], ctl & CTL_INIT);
  busy = 0;
}

static void request(uint8_t ctl) {
  uint8_t sreg = SREG;
  cli();
  ctlPending |= ctl;
  SREG = sreg;
}

static void timerBegin() {
  TCCR1A = 0;
  TCCR1B = _BV(WGM12) | _BV(CS11) | _BV(CS10);   // CTC, clk/64 = 4 us per tick
  TCNT1 = 0;
  OCR1A = slotTicks - 1;
  TIMSK1 = _BV(OCIE1A);
}

// ------------------------------------------------------------------ engine state
static uint8_t content[NPIX / 2];   // static picture, 4 bits per pixel
static uint8_t from[NPIX / 2];      // panel snapshot when the running transition started (4 bits/pixel)
static uint8_t cur[NPIX];           // what is shown, 0..255, after fading
static uint8_t scr[SCROLL_MAX];     // scroll window, one bit per pixel
static uint8_t scrN = 0;
static int16_t scrSpeed = 0;        // px/s * 16
static uint16_t scrOffset = 0;      // 1/256 px
static unsigned long scrT0 = 0;
static bool scrolling = false;
static int16_t scrBase = 0;         // per frame: window column under screen column 0 ...
static uint8_t scrFrac = 0;         // ... and the sub-pixel part

static bool gray = true;
static uint16_t riseMs = 40, fallMs = 160;
static bool scrSub = false;         // sub-pixel (blended) scrolling; off = crisp whole-pixel steps

static uint8_t fxId = FX_NONE;
static uint16_t fxMs = 0;
static unsigned long fxT0 = 0;
static uint8_t fxRows = 0xFF;
static uint8_t fxCols[MC_MODULES];
static uint16_t fxP = 0, fxE = 0;   // per frame: progress and eased progress, 0..256

// brightness 0..255 (perceptual) -> display level 0..7 (duty k/7), gamma 2.2:
// level k from 255 * ((k - 0.5) / 7) ^ (1 / 2.2) = 77, 127, 160, 186, 209, 229, 247
static const uint8_t LEVEL[256] PROGMEM = {
  0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
  0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
  0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1,
  1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 2,
  2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2,
  3, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3, 4, 4, 4, 4, 4, 4,
  4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5,
  5, 5, 5, 5, 5, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 7, 7, 7, 7, 7, 7, 7, 7, 7};

static inline uint8_t lerp8(uint8_t a, uint8_t b, uint16_t f) {   // f = 0..256
  return a + (int16_t)(((int16_t)b - a) * (int16_t)f >> 8);
}

static inline uint8_t clamp8(int16_t v) { return v < 0 ? 0 : v > 255 ? 255 : v; }

static uint16_t ease(uint16_t p) {    // ease-in-out on 0..256
  if (p < 128) return (uint32_t)p * p / 128;
  uint16_t q = 256 - p;
  return 256 - (uint32_t)q * q / 128;
}

// a fixed shuffle of 0..255: per-pixel / per-column random delays without any math
static const uint8_t SHUFFLE[256] PROGMEM = {
  106, 178, 186, 37, 32, 2, 254, 154, 115, 243, 83, 27, 248, 25, 218, 122, 91, 216, 123, 105, 184, 173, 64, 200, 255, 66, 28, 219, 44, 59, 49, 247,
  99, 240, 85, 96, 227, 41, 94, 251, 190, 60, 100, 81, 82, 112, 67, 168, 188, 4, 198, 39, 181, 77, 214, 239, 231, 152, 97, 3, 225, 120, 86, 176,
  217, 203, 8, 197, 7, 241, 234, 13, 213, 187, 245, 224, 71, 58, 6, 156, 65, 193, 40, 196, 207, 47, 68, 159, 167, 0, 229, 128, 175, 75, 177, 1,
  139, 84, 103, 102, 238, 145, 157, 133, 199, 153, 45, 53, 135, 183, 124, 110, 130, 104, 150, 113, 35, 70, 51, 226, 21, 191, 151, 237, 117, 132, 50, 179,
  33, 169, 55, 206, 172, 29, 43, 90, 118, 5, 88, 98, 72, 170, 79, 192, 194, 121, 69, 233, 235, 195, 202, 189, 89, 162, 185, 201, 215, 19, 10, 164,
  125, 253, 171, 42, 212, 131, 209, 249, 155, 73, 114, 87, 126, 134, 180, 221, 20, 62, 204, 63, 76, 92, 116, 220, 119, 80, 109, 136, 205, 127, 52, 158,
  222, 228, 16, 182, 140, 246, 95, 48, 163, 208, 148, 26, 46, 174, 143, 78, 146, 30, 138, 36, 236, 74, 34, 142, 11, 56, 250, 252, 223, 147, 230, 244,
  160, 161, 57, 31, 144, 211, 15, 108, 141, 23, 61, 17, 107, 111, 22, 9, 54, 129, 232, 14, 149, 93, 24, 137, 210, 18, 12, 166, 101, 38, 242, 165};
static inline uint8_t hash8(uint16_t i) { return pgm_read_byte(&SHUFFLE[(uint8_t)(i ^ (i >> 8))]); }

static void putColumn(uint8_t x, uint8_t bits) {
  uint8_t *c = content + x * 4;
  for (uint8_t j = 0; j < 4; j++) {
    c[j] = ((bits & 1) ? 0x0F : 0) | ((bits & 2) ? 0xF0 : 0);
    bits >>= 2;
  }
}

static inline __attribute__((always_inline)) bool scrBit(int16_t u, uint8_t y) {
  return u >= 0 && u < scrN && (scr[u] >> y & 1);
}

// the incoming picture (static or scrolling), 0..255; 0 outside the panel
static inline __attribute__((always_inline)) uint8_t live(int16_t x, int8_t y) {
  if (x < 0 || x >= WIDTH || y < 0 || y > 7) return 0;
  if (!scrolling) {
    uint8_t v = content[x * 4 + (y >> 1)];
    return ((y & 1) ? v >> 4 : v & 0x0F) * 17;
  }
  int16_t u = x + scrBase;
  uint16_t a = scrBit(u, y) ? 256 - scrFrac : 0, b = scrBit(u + 1, y) ? scrFrac : 0;
  uint16_t s = a + b;
  return s > 255 ? 255 : s;
}

static inline __attribute__((always_inline)) uint8_t old(int16_t x, int8_t y) {
  if (x < 0 || x >= WIDTH || y < 0 || y > 7 || !(fxRows >> y & 1)) return 0;
  uint8_t v = from[x * 4 + (y >> 1)];
  return ((y & 1) ? v >> 4 : v & 0x0F) * 17;
}
static inline __attribute__((always_inline)) uint8_t neu(int16_t x, int8_t y) {
  return (y >= 0 && y <= 7 && !(fxRows >> y & 1)) ? 0 : live(x, y);
}

// Per-frame values of the running transition (so the per-pixel work stays cheap)
static int16_t fxA, fxB;
static bool fxSecond;
static int16_t fxRow[8];

static void fxPrepare() {
  const uint16_t p = fxP, e = fxE;
  switch (fxId) {
    case FX_SLIDE_UP:
    case FX_SLIDE_DOWN:
      fxA = e * 8;                                           // rows moved, 1/256 row
      break;
    case FX_PUSH_LEFT:
      fxA = (uint32_t)e * WIDTH;                             // columns moved, 1/256 column
      break;
    case FX_SCAN:
      fxA = (int16_t)((uint32_t)e * (WIDTH + 8)) - 4 * 256;  // bar position, 1/256 column
      break;
    case FX_CRT: {
      fxSecond = p >= 128;
      uint16_t q = fxSecond ? (256 - p) * 2 : p * 2;         // 0 = full picture, 256 = dot
      fxA = q < 154 ? 256 - (uint32_t)q * 256 / 154 : 0;     // vertical scale
      if (fxA > 51) {                                        // squashed picture: source row per row
        uint16_t inv = 65536UL / fxA;
        for (uint8_t y = 0; y < 8; y++) fxRow[y] = 896 + (int16_t)(((int32_t)(y * 256 - 896) * inv) >> 8);
      } else {
        fxA = 0;                                             // a bright line ...
      }
      fxB = q < 154 ? WIDTH * 128 : (uint32_t)(256 - q) * (WIDTH * 128) / 102;   // ... of this half width
      if (fxB < 128) fxB = 128;
      break;
    }
    case FX_CURTAIN: {
      int16_t c = (WIDTH - 1) * 128;
      fxSecond = p >= 128;
      fxA = fxSecond ? (int16_t)((uint32_t)ease((p - 128) * 2) * (c + 256) / 256)       // opening radius
                     : (int16_t)((uint32_t)ease(p * 2) * (c + 512) / 256) - 256;      // closing reach
      break;
    }
  }
}

// column x part way through the running transition -> o[0..7]
static void effectColumn(uint8_t x, uint8_t *o) {
  const uint16_t p = fxP, e = fxE;
  switch (fxId) {
    case FX_FADE:
      for (uint8_t y = 0; y < 8; y++) o[y] = lerp8(old(x, y), neu(x, y), e);
      return;
    case FX_SLIDE_UP:           // old pushed up and out by the new one rising from below
      for (uint8_t y = 0; y < 8; y++) {
        uint16_t s = y * 256 + fxA;
        int8_t k = s >> 8;
        uint8_t a = k < 8 ? old(x, k) : neu(x, k - 8);
        uint8_t b = k + 1 < 8 ? old(x, k + 1) : neu(x, k - 7);
        o[y] = lerp8(a, b, s & 255);
      }
      return;
    case FX_SLIDE_DOWN:
      for (uint8_t y = 0; y < 8; y++) {
        int16_t s = y * 256 - fxA;
        int8_t k = s >> 8;      // floor
        uint8_t a = k >= 0 ? old(x, k) : neu(x, k + 8);
        uint8_t b = k + 1 >= 0 ? old(x, k + 1) : neu(x, k + 9);
        o[y] = lerp8(a, b, s & 255);
      }
      return;
    case FX_PUSH_LEFT: {        // both screens move left together
      uint16_t s = x * 256 + fxA;
      int16_t k = s >> 8;
      for (uint8_t y = 0; y < 8; y++) {
        uint8_t a = k < WIDTH ? old(k, y) : neu(k - WIDTH, y);
        uint8_t b = k + 1 < WIDTH ? old(k + 1, y) : neu(k + 1 - WIDTH, y);
        o[y] = lerp8(a, b, s & 255);
      }
      return;
    }
    case FX_DISSOLVE:           // every pixel cross-fades in its own short window, with a glint
      for (uint8_t y = 0; y < 8; y++) {
        uint8_t h = hash8(x * 8 + y);
        int16_t t = (int16_t)p * 4 - h * 3;
        uint16_t f = t < 0 ? 0 : t > 256 ? 256 : t;
        uint8_t v = lerp8(old(x, y), neu(x, y), f);
        if (f > 0 && f < 256) {
          int16_t g = 150 - ((abs((int16_t)f - 128) * 150) >> 7);
          if (g > v) v = g;
        }
        o[y] = v;
      }
      return;
    case FX_SCAN: {             // a bright bar with a glowing tail sweeps left to right
      int16_t d = x * 256 - fxA;
      int16_t g = d < 0 ? 255 + (d >> 2) : 255 - d;
      for (uint8_t y = 0; y < 8; y++) {
        uint8_t base = d < 0 ? neu(x, y) : old(x, y);
        o[y] = g > base ? clamp8(g) : base;
      }
      return;
    }
    case FX_GRAVITY: {          // old columns fall off one after another, new ones drop in
      uint8_t st = hash8(x * 37 + 5);
      int16_t t = (int16_t)(((int32_t)p - (st * 90 >> 8)) * 395 >> 8);   // (p - delay) / 0.65
      if (t < 0) t = 0;
      if (t > 256) t = 256;
      if (t < 128) {
        uint16_t s = t * 2;
        int16_t fall = (uint32_t)s * s * 9 >> 8;
        for (uint8_t y = 0; y < 8; y++) {
          int16_t pos = y * 256 - fall;
          int8_t k = pos >> 8;
          o[y] = lerp8(old(x, k), old(x, k + 1), pos & 255);
        }
      } else {
        uint16_t s = (t - 128) * 2;
        uint16_t off = (65536UL - (uint32_t)s * s) >> 5;    // 8 rows -> 0
        for (uint8_t y = 0; y < 8; y++) {
          uint16_t pos = y * 256 + off;
          int8_t k = pos >> 8;
          o[y] = lerp8(k < 8 ? neu(x, k) : 0, k + 1 < 8 ? neu(x, k + 1) : 0, pos & 255);
        }
      }
      return;
    }
    case FX_CRT:                // old TV: collapse to a line, then to a dot, and open up again
      if (fxA) {
        for (uint8_t y = 0; y < 8; y++) {
          int16_t r = fxRow[y];
          if (r < -255 || r >= 8 * 256) { o[y] = 0; continue; }
          int8_t k = r >> 8;
          uint8_t a = fxSecond ? neu(x, k) : old(x, k), b = fxSecond ? neu(x, k + 1) : old(x, k + 1);
          uint8_t v = lerp8(a, b, r & 255);
          o[y] = v ? clamp8(v + ((256 - fxA) >> 1)) : 0;   // brighter as it squashes
        }
      } else {
        int16_t d = abs(x * 256 - (WIDTH - 1) * 128);
        uint8_t line = d <= fxB ? 255 : clamp8(255 - (d - fxB));
        for (uint8_t y = 0; y < 8; y++) o[y] = (y == 3 || y == 4) ? line : (y == 2 || y == 5) ? line / 5 : 0;
      }
      return;
    case FX_CURTAIN: {          // lit edges close from both sides, then open on the new screen
      int16_t d = fxSecond ? abs(x * 256 - (WIDTH - 1) * 128) : min(x, WIDTH - 1 - x) * 256;
      int16_t g = 255 - abs(d - fxA) * 4 / 3;
      for (uint8_t y = 0; y < 8; y++) {
        uint8_t base = fxSecond ? (d < fxA ? neu(x, y) : 0) : (d < fxA ? 0 : old(x, y));
        o[y] = g > base ? clamp8(g) : base;
      }
      return;
    }
  }
  for (uint8_t y = 0; y < 8; y++) o[y] = live(x, y);
}

static uint16_t fps = 0;
static uint16_t renderUs = 0, renderPeak = 0;   // longest frame render in the last second
static unsigned long lastRender = 0;

// One engine frame: content -> transition -> fade -> bit planes (back buffer).
static void renderFrame(unsigned long now) {
  uint16_t dt = now - lastRender;
  lastRender = now;
  if (dt > 100) dt = 100;
  if (scrolling) {
    unsigned long el = now - scrT0;
    if (el > 30000UL) el = 30000UL;
    int32_t pos = scrOffset + (int32_t)scrSpeed * (int32_t)el * 2 / 125;   // speed/16 px/s -> 1/256 px
    if (scrSub) {
      scrBase = pos >> 8;
      scrFrac = pos & 255;
    } else {                        // snap to whole pixels (still on the MCU's own clock)
      scrBase = (pos + 128) >> 8;
      scrFrac = 0;
    }
  }
  if (fxId != FX_NONE) {
    unsigned long el = now - fxT0;
    if (el >= fxMs) fxId = FX_NONE;
    else { fxP = el * 256UL / fxMs; fxE = ease(fxP); fxPrepare(); }
  }
  uint16_t up = riseMs ? 255UL * dt / riseMs : 255, down = fallMs ? 255UL * dt / fallMs : 255;
  if (!up) up = 1;
  if (!down) down = 1;
  if (scrolling && fxId == FX_NONE) up = down = 255;   // no afterglow on moving text: it smears

  uint8_t (*pl)[8][MC_MODULES] = planes[front ^ 1];
  memset(pl, 0, sizeof(planes[0]));
  uint8_t *c = cur;
  uint8_t col[8];
  for (uint8_t x = 0; x < WIDTH; x++) {
    uint8_t m = x >> 3, cx = x & 7;
    uint8_t chain = MC_DIN_ON_RIGHT ? (MC_MODULES - 1 - m) : m;
    if (fxId != FX_NONE && (fxCols[m] >> cx & 1)) effectColumn(x, col);
    else if (!scrolling) {
      const uint8_t *n = content + x * 4;
      for (uint8_t j = 0; j < 4; j++) {
        col[2 * j] = (n[j] & 0x0F) * 17;
        col[2 * j + 1] = (n[j] >> 4) * 17;
      }
    } else {                                   // scrolling: blend two window columns
      int16_t u = x + scrBase;
      uint8_t ca = (u >= 0 && u < scrN) ? scr[u] : 0, cb = (u + 1 >= 0 && u + 1 < scrN) ? scr[u + 1] : 0;
      uint16_t wa = 256 - scrFrac, wb = scrFrac;
      for (uint8_t y = 0; y < 8; y++) {
        uint16_t v = ((ca & 1) ? wa : 0) + ((cb & 1) ? wb : 0);
        col[y] = v > 255 ? 255 : v;
        ca >>= 1;
        cb >>= 1;
      }
    }
    for (uint8_t y = 0; y < 8; y++, c++) {
      uint8_t t = col[y];
      uint8_t v = *c;
      if (t > v) v = ((uint16_t)(t - v) > up) ? v + up : t;
      else if (t < v) v = ((uint16_t)(v - t) > down) ? v - down : t;
      *c = v;
      uint8_t lv = gray ? pgm_read_byte(&LEVEL[v]) : (v >= 128 ? 7 : 0);
      if (!lv) continue;
#if MC_DIG_ROWS
      uint8_t reg = MC_REV_ROWS ? 7 - y : y, bit = 1 << (MC_REV_COLS ? cx : 7 - cx);
#else
      uint8_t reg = MC_REV_COLS ? 7 - cx : cx, bit = 1 << (MC_REV_ROWS ? 7 - y : y);
#endif
      if (lv & 1) pl[0][reg][chain] |= bit;
      if (lv & 2) pl[1][reg][chain] |= bit;
      if (lv & 4) pl[2][reg][chain] |= bit;
    }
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
  for (uint8_t i = 0; i < 5 && x + i < WIDTH; i++) putColumn(x + i, pgm_read_byte(&DIGITS[d][i]));
}

static void renderFallback(unsigned long now) {
  memset(content, 0, sizeof(content));
  scrolling = false;
  if (!timeKnown) {
    // "waiting for Linux" scanner (the fade turns it into a comet)
    uint8_t pos = (now / 60) % (2 * WIDTH - 2);
    if (pos >= WIDTH) pos = 2 * WIDTH - 2 - pos;
    putColumn(pos, 0x18);
    return;
  }
  uint32_t s = (timeBase + (now - timeSyncMs) / 1000UL) % 86400UL;
  uint8_t h = s / 3600, m = (s / 60) % 60;
  // layout matches the Linux clock screen: [d][1][d][2][:][2][d][1][d], centred
  uint8_t x = (WIDTH - 27) / 2;
  drawDigit(x, h / 10); drawDigit(x + 6, h % 10);
  if ((now - timeSyncMs) % 1000 < 500) putColumn(x + 13, 0x14);  // colon
  drawDigit(x + 16, m / 10); drawDigit(x + 22, m % 10);
  uint8_t bar = (uint8_t)((s % 60) * WIDTH / 60);
  for (uint8_t i = 0; i < bar; i++) content[i * 4 + 3] |= 0xF0;   // seconds bar on the bottom row
}

static void testPattern(uint8_t id) {
  memset(content, 0, sizeof(content));
  scrolling = false;
  fxId = FX_NONE;
  if (id == 0) {          // module numbers 1 2 3 4 from the left (mirroring shows up in the digits)
    for (uint8_t m = 0; m < MC_MODULES; m++) drawDigit(m * 8 + 2, (m + 1) % 10);
  } else if (id == 1) {   // all on
    memset(content, 0xFF, sizeof(content));
  } else if (id == 2) {   // checkerboard
    for (uint8_t x = 0; x < WIDTH; x++) putColumn(x, (x & 1) ? 0xAA : 0x55);
  } else {                // gray ramp: dark on the left, full on the right
    for (uint8_t x = 0; x < WIDTH; x++) {
      uint8_t n = x * 16 / WIDTH;
      memset(content + x * 4, n | n << 4, 4);
    }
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

// ------------------------------------------------------------------ sound (D6, OC4D)
#define ABUF 512                       // stream buffer: ~46 ms at 11 kHz
static uint8_t aring[ABUF];
static volatile uint16_t aHead = 0, aTail = 0;
static volatile uint8_t aActive = 0;   // samples have been arriving (for the underrun count)
static volatile uint16_t underruns = 0;
static volatile uint16_t d6Hi = 0, d6N = 0;   // D6 read back in the sample interrupt (wiring check)
static uint8_t d6Duty = 255;                   // % of samples D6 was high in the last second (255 = idle)
// The 46.9 kHz carrier can beat with a class-D amp and whine, so D6 is let go
// (high impedance) after 100 ms of silence. The filter capacitor keeps the
// node at the mid level, so starting and stopping makes no pop.
static volatile uint8_t pwmOn = 0;
static volatile uint16_t idleSamples = 0;
#define IDLE_OFF 1103                          // samples of silence before the carrier stops
static volatile uint16_t toneInc = 0, toneLeft = 0, toneEnv = 0, toneStep = 0;
static volatile uint8_t toneVol = 0;
static volatile uint16_t buzzInc = 0;  // piezo on MC_BUZZER_PIN, square wave made in the same interrupt
static volatile uint16_t buzzLeft = 0;
static volatile uint8_t *buzzPin;
static uint8_t buzzMask;
#define SAMPLE_HZ 11027                // 16 MHz / 1451

// G.711 mu-law -> 10-bit PWM value (512 = silence)
static const uint16_t ULAW10[256] PROGMEM = {
  11, 27, 43, 59, 75, 91, 107, 123, 139, 155, 171, 187, 203, 219, 235, 251,
  263, 271, 279, 287, 294, 302, 310, 318, 326, 334, 342, 350, 358, 366, 374, 382,
  388, 392, 396, 400, 404, 408, 412, 416, 420, 424, 428, 432, 436, 440, 444, 448,
  451, 453, 455, 457, 459, 461, 463, 465, 467, 469, 471, 473, 475, 477, 479, 481,
  483, 484, 485, 486, 487, 488, 489, 490, 491, 492, 493, 494, 495, 496, 497, 498,
  498, 499, 499, 500, 500, 501, 501, 502, 502, 503, 503, 504, 504, 505, 505, 506,
  506, 506, 507, 507, 507, 507, 508, 508, 508, 508, 509, 509, 509, 509, 510, 510,
  510, 510, 510, 511, 511, 511, 511, 511, 511, 511, 511, 512, 512, 512, 512, 512,
  1013, 997, 981, 965, 949, 933, 917, 901, 885, 869, 853, 837, 821, 805, 789, 773,
  761, 753, 745, 737, 730, 722, 714, 706, 698, 690, 682, 674, 666, 658, 650, 642,
  636, 632, 628, 624, 620, 616, 612, 608, 604, 600, 596, 592, 588, 584, 580, 576,
  573, 571, 569, 567, 565, 563, 561, 559, 557, 555, 553, 551, 549, 547, 545, 543,
  541, 540, 539, 538, 537, 536, 535, 534, 533, 532, 531, 530, 529, 528, 527, 526,
  526, 525, 525, 524, 524, 523, 523, 522, 522, 521, 521, 520, 520, 519, 519, 518,
  518, 518, 517, 517, 517, 517, 516, 516, 516, 516, 515, 515, 515, 515, 514, 514,
  514, 514, 514, 513, 513, 513, 513, 513, 513, 513, 513, 512, 512, 512, 512, 512};
static const int8_t SINE[256] PROGMEM = {
  0, 3, 6, 9, 12, 16, 19, 22, 25, 28, 31, 34, 37, 40, 43, 46,
  49, 51, 54, 57, 60, 63, 65, 68, 71, 73, 76, 78, 81, 83, 85, 88,
  90, 92, 94, 96, 98, 100, 102, 104, 106, 107, 109, 111, 112, 113, 115, 116,
  117, 118, 120, 121, 122, 122, 123, 124, 125, 125, 126, 126, 126, 127, 127, 127,
  127, 127, 127, 127, 126, 126, 126, 125, 125, 124, 123, 122, 122, 121, 120, 118,
  117, 116, 115, 113, 112, 111, 109, 107, 106, 104, 102, 100, 98, 96, 94, 92,
  90, 88, 85, 83, 81, 78, 76, 73, 71, 68, 65, 63, 60, 57, 54, 51,
  49, 46, 43, 40, 37, 34, 31, 28, 25, 22, 19, 16, 12, 9, 6, 3,
  0, -3, -6, -9, -12, -16, -19, -22, -25, -28, -31, -34, -37, -40, -43, -46,
  -49, -51, -54, -57, -60, -63, -65, -68, -71, -73, -76, -78, -81, -83, -85, -88,
  -90, -92, -94, -96, -98, -100, -102, -104, -106, -107, -109, -111, -112, -113, -115, -116,
  -117, -118, -120, -121, -122, -122, -123, -124, -125, -125, -126, -126, -126, -127, -127, -127,
  -127, -127, -127, -127, -126, -126, -126, -125, -125, -124, -123, -122, -122, -121, -120, -118,
  -117, -116, -115, -113, -112, -111, -109, -107, -106, -104, -102, -100, -98, -96, -94, -92,
  -90, -88, -85, -83, -81, -78, -76, -73, -71, -68, -65, -63, -60, -57, -54, -51,
  -49, -46, -43, -40, -37, -34, -31, -28, -25, -22, -19, -16, -12, -9, -6, -3};

static inline void pwmOut(uint16_t v) {
  TC4H = v >> 8;
  OCR4D = v & 0xFF;
}

ISR(TIMER3_COMPA_vect) {
  static uint16_t tonePh = 0, buzzPh = 0;
  if (pwmOn && d6N < 60000) { d6N++; if (PIND & _BV(7)) d6Hi++; }
  uint16_t out = 512;
  uint16_t t = aTail;
  bool sound = true;
  if (t != aHead) {
    out = pgm_read_word(&ULAW10[aring[t]]);
    aTail = t + 1 == ABUF ? 0 : t + 1;
  } else {
    sound = toneLeft;
    if (aActive) { underruns++; aActive = 0; }
    if (toneLeft) {
      tonePh += toneInc;
      uint8_t amp = ((uint16_t)toneVol * (toneEnv >> 8)) >> 8;
      out = 512 + (((int16_t)(int8_t)pgm_read_byte(&SINE[tonePh >> 8]) * amp) >> 6);
      if (toneEnv > toneStep) toneEnv -= toneStep;
      if (--toneLeft < 64) toneEnv = toneEnv > 1024 ? toneEnv - 1024 : 0;   // short release, no click
    }
  }
  pwmOut(out);
  if (sound) {
    idleSamples = 0;
    if (!pwmOn) {                      // carrier on: OC4D drives D6 again
      pwmOn = 1;
      TCCR4C = _BV(COM4D1) | _BV(PWM4D);
      DDRD |= _BV(7);
    }
  } else if (pwmOn && ++idleSamples > IDLE_OFF) {
    pwmOn = 0;                         // carrier off, D6 high impedance
    TCCR4C = _BV(PWM4D);
    DDRD &= ~_BV(7);
    PORTD &= ~_BV(7);
  }
  if (buzzLeft) {
    uint16_t before = buzzPh;
    buzzPh += buzzInc;
    if ((before ^ buzzPh) & 0x8000) *buzzPin = buzzMask;     // toggle = square wave
    if (--buzzLeft == 0 && (buzzPh & 0x8000)) *buzzPin = buzzMask;   // end low
  }
}

static void audioBegin() {
  DDRD &= ~_BV(7);                     // D6 (OC4D) stays high impedance until there is sound
  PORTD &= ~_BV(7);
  PLLFRQ = (PLLFRQ & ~(_BV(PLLTM1) | _BV(PLLTM0))) | _BV(PLLTM0);   // Timer4 clock = PLL 48 MHz
  TCCR4A = 0;
  TCCR4B = 0;
  TCCR4D = 0;                          // fast PWM
  TC4H = 3; OCR4C = 0xFF;              // TOP 1023 -> 46.9 kHz carrier
  pwmOut(512);
  TCCR4C = _BV(PWM4D);                 // OC4D connected only while playing (see pwmOn)
  TCCR4B = _BV(CS40);
  pinMode(MC_BUZZER_PIN, OUTPUT);
  digitalWrite(MC_BUZZER_PIN, LOW);
  buzzPin = portInputRegister(digitalPinToPort(MC_BUZZER_PIN));
  buzzMask = digitalPinToBitMask(MC_BUZZER_PIN);
  TCCR3A = 0;
  TCCR3B = _BV(WGM32) | _BV(CS30);    // CTC, clk/1
  OCR3A = 1450;                        // 11027 Hz sample clock
  TIMSK3 = _BV(OCIE3A);
}

static uint16_t audioFree() {
  uint8_t sreg = SREG;
  cli();
  uint16_t used = aHead >= aTail ? aHead - aTail : ABUF - aTail + aHead;
  SREG = sreg;
  return ABUF - 1 - used;
}

static void audioStop() {
  uint8_t sreg = SREG;
  cli();
  aHead = aTail;
  aActive = 0;
  toneLeft = 0;
  SREG = sreg;
}

static void playTone(uint16_t hz, uint16_t ms, uint8_t vol, uint8_t flags) {
  uint32_t n = (uint32_t)ms * SAMPLE_HZ / 1000;
  if (n > 65535) n = 65535;
  uint8_t sreg = SREG;
  cli();
  toneInc = (uint32_t)hz * 65536UL / SAMPLE_HZ;
  toneVol = vol;
  toneEnv = 0xFFFF;
  toneStep = (flags & 1) && n ? 0xFFFF / n : 0;
  toneLeft = hz ? n : 0;
  SREG = sreg;
}

static void buzz(uint16_t hz, uint16_t ms) {
  uint32_t n = (uint32_t)ms * SAMPLE_HZ / 1000;
  if (n > 65535) n = 65535;
  uint8_t sreg = SREG;
  cli();
  buzzInc = (uint32_t)hz * 2 * 65536UL / SAMPLE_HZ / 2;
  buzzLeft = hz ? n : 0;
  SREG = sreg;
  if (!hz) digitalWrite(MC_BUZZER_PIN, LOW);
}

// ------------------------------------------------------------------ parser
// Sound packets are copied straight into the stream buffer while they arrive
// and committed only when the CRC matches, so they need no packet buffer.
#define PBUF (NPIX / 2 > 4 + SCROLL_MAX ? NPIX / 2 : 4 + SCROLL_MAX)
struct Parser {
  Stream *io;
  uint8_t *buf;
  uint8_t cap;
  uint8_t state, cmd, len, idx, crc;
  uint16_t aw;                         // write position in the stream buffer
  bool drop;                           // sound packet did not fit
};
static uint16_t audioDrops = 0;

// Free-RAM watermark: the gap between the variables and the stack is filled
// with a pattern at boot; the untouched part is what the stack never used.
extern uint8_t __bss_end;
static void stackPaint() {
  uint8_t *p = &__bss_end;
  uint8_t here;
  while (p < &here - 32) *p++ = 0xA5;
}
static uint16_t stackFree() {
  uint8_t *p = &__bss_end;
  uint16_t n = 0;
  while (*p++ == 0xA5) n++;
  return n;
}

static void sendStatus(Stream *io) {
  uint16_t sf = stackFree();
  uint16_t ldr = analogRead(MC_LDR_PIN);
  uint32_t up = millis() / 1000;
  uint8_t p[24] = {FW_VERSION, MC_MODULES, (uint8_t)ldr, (uint8_t)(ldr >> 8),
                   (uint8_t)framesRx, (uint8_t)(framesRx >> 8), (uint8_t)(framesRx >> 16), (uint8_t)(framesRx >> 24),
                   (uint8_t)crcErrors, (uint8_t)(crcErrors >> 8), (uint8_t)up, (uint8_t)(up >> 8),
                   (uint8_t)fps, (uint8_t)(fps >> 8), gray, (uint8_t)renderUs, (uint8_t)(renderUs >> 8),
                   (uint8_t)underruns, (uint8_t)(underruns >> 8), (uint8_t)audioDrops, (uint8_t)(audioDrops >> 8),
                   (uint8_t)sf, (uint8_t)(sf >> 8), d6Duty};
  uint8_t crc = crc8(crc8(0, CMD_STATUS), sizeof(p));
  io->write(0xA5); io->write(0x5A); io->write(CMD_STATUS); io->write((uint8_t)sizeof(p));
  for (uint8_t i = 0; i < sizeof(p); i++) { io->write(p[i]); crc = crc8(crc, p[i]); }
  io->write(crc);
}

static void gotContent(unsigned long now) {
  lastFrameMs = now;
  framesRx++;
  testActive = false;
}

static void handle(Parser &p) {
  unsigned long now = millis();
  const uint8_t *b = p.buf;
  switch (p.cmd) {
    case CMD_FRAME:
      if (p.len == WIDTH) {
        for (uint8_t x = 0; x < WIDTH; x++) putColumn(x, b[x]);
        scrolling = false;
        gotContent(now);
      }
      break;
    case CMD_GRAY:
      if (p.len == NPIX / 2) {
        memcpy(content, b, NPIX / 2);
        scrolling = false;
        gotContent(now);
      }
      break;
    case CMD_SCROLL:
      if (p.len >= 4) {
        scrSpeed = (int16_t)(b[0] | (b[1] << 8));
        scrOffset = b[2] | (b[3] << 8);
        scrN = p.len - 4;
        memcpy(scr, b + 4, scrN);
        scrT0 = now;
        scrolling = true;
        gotContent(now);
      }
      break;
    case CMD_TRANS:
      if (p.len >= 3) {
        fxId = b[0] < FX_COUNT ? b[0] : FX_FADE;
        fxMs = b[1] | (b[2] << 8);
        fxRows = p.len >= 4 ? b[3] : 0xFF;
        for (uint8_t m = 0; m < MC_MODULES; m++) fxCols[m] = p.len >= 4 + MC_MODULES ? b[4 + m] : 0xFF;
        if (!fxMs) fxId = FX_NONE;
        fxT0 = now;
        fxP = fxE = 0;
        for (uint16_t i = 0; i < NPIX; i += 2) {
          uint8_t a = cur[i] + 8 > 255 ? 15 : (cur[i] + 8) / 17, c = cur[i + 1] + 8 > 255 ? 15 : (cur[i + 1] + 8) / 17;
          from[i >> 1] = a | c << 4;
        }
      }
      break;
    case CMD_FX:
      if (p.len >= 5) {
        gray = b[0];
        riseMs = b[1] | (b[2] << 8);
        fallMs = b[3] | (b[4] << 8);
        if (p.len >= 7) {
          uint16_t us = b[5] | (b[6] << 8);
          us = constrain(us, 600, 4000) / 4;
          uint8_t sreg = SREG;
          cli();
          slotTicks = us;
          SREG = sreg;
        }
        scrSub = p.len >= 8 && (b[7] & 1);
      }
      break;
    case CMD_BRIGHT:
      if (p.len == 1) { brightness = b[0] & 0x0F; request(CTL_BRIGHT); }
      break;
    case CMD_TIME:
      if (p.len == 4) {
        timeBase = (uint32_t)b[0] | ((uint32_t)b[1] << 8) | ((uint32_t)b[2] << 16) | ((uint32_t)b[3] << 24);
        timeSyncMs = now;
        timeKnown = true;
      }
      break;
    case CMD_PING:
      sendStatus(p.io);
      break;
    case CMD_TEST:
      testPattern(p.len ? b[0] : 0);
      lastFrameMs = now;
      testActive = true;
      break;
    case CMD_POWER:
      if (p.len == 1) { powerOn = b[0] ? 1 : 0; request(CTL_POWER); }
      break;
    case CMD_BUZZ:
      if (p.len == 4) {
        uint16_t hz = b[0] | (b[1] << 8), ms = b[2] | (b[3] << 8);
        buzz(ms ? hz : 0, ms);
      }
      break;
    case CMD_TONE:
      if (p.len >= 6) playTone(b[0] | (b[1] << 8), b[2] | (b[3] << 8), b[4], b[5]);
      break;
    case CMD_AUDIO:          // (non-empty sound packets never get here, see feed())
      audioStop();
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
        if (p.cmd == CMD_AUDIO && b) {
          p.state = 6;
          p.drop = b > audioFree();
          p.aw = aHead;
        } else {
          p.state = (b > p.cap) ? 0 : (b ? 4 : 5);
        }
        break;
      case 6:                // sound samples straight into the ring
        p.crc = crc8(p.crc, b);
        if (!p.drop) {
          aring[p.aw] = b;
          if (++p.aw == ABUF) p.aw = 0;
        }
        if (++p.idx >= p.len) p.state = 7;
        break;
      case 7:
        if (b != p.crc) crcErrors++;
        else if (p.drop) audioDrops++;
        else {
          uint8_t sreg = SREG;
          cli();
          aHead = p.aw;
          aActive = 1;
          SREG = sreg;
        }
        p.state = 0;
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

static uint8_t linkBuf[PBUF];
static uint8_t usbBuf[4 + SCROLL_MAX];      // USB: everything but grayscale frames
static Parser linkParser = {&Serial1, linkBuf, sizeof(linkBuf)};
static Parser usbParser = {&Serial, usbBuf, sizeof(usbBuf)};

// ------------------------------------------------------------------ main
void setup() {
  stackPaint();
  digitalWrite(MC_CS_PIN, HIGH);
  pinMode(MC_CS_PIN, OUTPUT);
  busBegin();
  delay(50);  // let the MAX7219s finish their power-on reset
  maxInit();
  writePlane(planes[0][0], true);   // blank
  timerBegin();
  audioBegin();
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
    request(CTL_INIT);
  }

  static unsigned long lastFallback = 0;
  if (!testActive && now - lastFrameMs > FALLBACK_MS && now - lastFallback > 50) {
    lastFallback = now;
    renderFallback(now);
  }

  // one frame per display cycle: the ISR takes the back buffer at the start of a cycle
  static uint16_t frames = 0;
  static unsigned long fpsT = 0;
  if (!backReady) {
    unsigned long t0 = micros();
    renderFrame(now);
    backReady = 1;
    frames++;
    uint16_t us = micros() - t0;
    if (us > renderPeak) renderPeak = us;
  }
  if (now - fpsT >= 1000) {
    fps = frames;
    renderUs = renderPeak;
    renderPeak = 0;
    frames = 0;
    fpsT = now;
    cli();
    uint16_t hi = d6Hi, n = d6N;
    d6Hi = d6N = 0;
    sei();
    d6Duty = n ? (uint32_t)hi * 100 / n : 255;
  }
}
