#pragma once
#include <Arduino.h>

// Callbacks into the main sketch.
struct WebHooks {
  void (*checkNow)();            // re-check the chart
  void (*applySettings)(bool chartChanged, bool timeChanged);
  String (*statusLine)();        // status bar items, one "label\tvalue" per line ("Problem" = error line)
  void (*showScreen)(int screen); // switch the display to a screen and draw it (for /screenshot?screen=)
};

void webBegin(const WebHooks& hooks);
void webLoop();
bool webUpdating();  // true while a firmware upload is in progress
