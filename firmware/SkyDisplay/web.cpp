#include "web.h"
#include "settings.h"
#include "config.h"
#include <WiFi.h>
#include <WebServer.h>
#include <ESPmDNS.h>
#include <ElegantOTA.h>
#include <WiFiManager.h>
#include "board.h"
#include "ui.h"
#include "obs.h"
#include "po.h"
#include "sound.h"
#include <esp_system.h>
#include <esp_core_dump.h>
#include <esp_flash.h>

static WebServer server(80);
static WebHooks hooks;
static volatile bool updating = false;  // firmware upload in progress: the screen shows a message instead of redrawing

static String esc(const String& s) {
  String o; o.reserve(s.length() + 8);
  for (char c : s) {
    switch (c) { case '&': o += "&amp;"; break; case '<': o += "&lt;"; break; case '>': o += "&gt;"; break;
                 case '"': o += "&quot;"; break; case '\'': o += "&#39;"; break; default: o += c; }
  }
  return o;
}

static bool authOk() {
  if (!cfg.webPassword.length()) return true;
  if (server.authenticate("admin", cfg.webPassword.c_str())) return true;
  server.requestAuthentication(BASIC_AUTH, "SkyDisplay");
  return false;
}

// Shared stylesheet. Tokens and components follow the ESP32 web UI style guide used by the ROR controller and
// SkyConditions_90640 (WEB_UI_STYLE_GUIDE.md there), so the observatory's devices look like one family.
static const char CSS[] PROGMEM = R"CSS(
:root{color-scheme:dark}
*{box-sizing:border-box}
body{font-family:Arial,sans-serif;background:#1a1a2e;color:#e0e0e0;max-width:1040px;margin:20px auto;padding:0 16px}
h1,h2{color:#a0c4ff}h1{margin:0 0 4px}h2{margin:0 0 14px;font-size:1.3em}h3{color:#81c784;margin:22px 0 10px;font-size:1.05em}
.page-sub{margin:0 0 14px;color:#8899aa;font-size:.9em}
a{color:#74b9ff;text-decoration:none}a:hover{color:#a0c4ff;text-decoration:underline}code{color:#a0c4ff}
.card{background:#16213e;border-radius:8px;padding:20px;margin-bottom:16px;box-shadow:0 2px 8px rgba(0,0,0,.4)}
.nav{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:12px}
.nav a{background:#0f3460;color:#e0e0e0;padding:8px 14px;border-radius:4px}
.nav a:hover{background:#16213e;color:#e0e0e0;text-decoration:none}
.nav a.warn{background:#7f4f00}.nav a.warn:hover{background:#a06200}
.status-card{padding:10px 16px}.status-bar{display:flex;flex-wrap:wrap;gap:6px 20px;font-size:.9em;align-items:center}
.status-label{color:#8899aa}.status-error{color:#e57373;margin-top:6px;font-size:.9em}
table{border-collapse:collapse;width:100%;max-width:720px}table,th,td{border:1px solid #2d3561}
th,td{padding:8px;text-align:left}th{background:#0f3460;width:40%;font-weight:normal}
button,.button{display:inline-block;background:#74b9ff;color:#1a1a2e;border:none;border-radius:4px;padding:8px 16px;font-size:.95em;font-weight:bold;font-family:inherit;cursor:pointer}
button:hover,.button:hover{background:#a0c4ff;color:#1a1a2e;text-decoration:none}
button:disabled{opacity:.5;cursor:default}
.button-danger,.button-danger:hover{background:#e57373}.button-danger:hover{filter:brightness(1.15)}
.button-row{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-top:16px}
.row{display:flex;flex-wrap:wrap;gap:10px;align-items:center}
input[type=text],input[type=password],input[type=number],input[type=email],select{display:block;width:100%;max-width:420px;background:#0f3460;color:#e0e0e0;border:1px solid #2d3561;border-radius:4px;padding:6px 8px;font-size:.95em;font-family:inherit}
input[type=number]{max-width:200px}
input:focus,select:focus{outline:2px solid #74b9ff;outline-offset:-1px}
.field{margin-bottom:16px}.field-label{display:block;font-weight:bold;margin-bottom:4px}
.field small,.note{display:block;margin-top:4px;color:#b0b0b0;font-size:.85em;max-width:680px;line-height:1.4}
.note{margin:0 0 16px}.warn-text{color:#ffb74d}
.field-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:0 24px;max-width:860px}
.field-grid.tight{grid-template-columns:repeat(auto-fit,minmax(120px,150px))}
.saved-banner,.alert-banner{background:#16213e;border-left:4px solid #81c784;color:#81c784;padding:10px 16px;border-radius:4px;margin-bottom:16px;font-weight:bold}
.alert-banner{border-left-color:#ffb74d;color:#ffb74d}
.tabs{display:flex;flex-wrap:wrap;gap:4px;border-bottom:2px solid #0f3460;margin-bottom:16px}
.tabs button{margin:0;border-radius:6px 6px 0 0;background:#16213e;color:#b0b0b0;padding:10px 14px;font-weight:bold}
.tabs button:hover{background:#0f3460;color:#b0b0b0}
.tabs button.active{background:#0f3460;color:#a0c4ff}
.tab{display:none}.tab.active{display:block}
.switch-container{display:flex;align-items:center;gap:10px;justify-content:flex-start;cursor:pointer;margin-bottom:16px}
.switch{position:relative;display:inline-block;width:46px;height:24px;flex:0 0 auto}
.switch input{opacity:0;width:0;height:0}
.slider{position:absolute;inset:0;background:#2d3561;border-radius:24px;transition:.2s}
.slider:before{content:'';position:absolute;width:18px;height:18px;left:3px;bottom:3px;background:#e0e0e0;border-radius:50%;transition:.2s}
input:checked+.slider{background:#81c784}input.danger:checked+.slider{background:#e57373}
input:checked+.slider:before{transform:translateX(22px)}
input:focus-visible+.slider{outline:2px solid #74b9ff;outline-offset:2px}
.switch-label{font-weight:bold}
.rigrow{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.4fr) minmax(0,1.4fr) auto;gap:8px 10px;align-items:center;margin-bottom:8px;max-width:860px}
.rigrow input[type=text]{max-width:none}.righead{font-weight:bold;font-size:.9em}
@media(max-width:620px){.rigrow{grid-template-columns:minmax(0,1fr) auto}.rigrow input:nth-child(1),.rigrow input:nth-child(2){grid-column:1/-1}.righead{display:none}.rigrow{padding-bottom:8px;border-bottom:1px solid #2d3561}}
)CSS";

static String opt(int v, int cur, const char* text) {
  return "<option value='" + String(v) + "'" + (v == cur ? " selected" : "") + ">" + text + "</option>";
}

// ---------- form pieces ----------
static String field(const String& label, const String& input, const String& hint = "") {
  String s = "<div class='field'><label><span class='field-label'>" + label + "</span>" + input + "</label>";
  if (hint.length()) s += "<small>" + hint + "</small>";
  return s + "</div>";
}
static String num(const char* name, int v, int lo, int hi) {
  return "<input type='number' name='" + String(name) + "' min='" + String(lo) + "' max='" + String(hi) + "' value='" + String(v) + "'>";
}
static const char* NOAUTO = " autocapitalize='none' autocorrect='off' autocomplete='off' spellcheck='false'";
static String txt(const char* name, const String& v, const char* extra = "") {
  return "<input type='text' name='" + String(name) + "' value='" + esc(v) + "'" + extra + ">";
}
// Toggle switch. With state, the label reads "Label: Enabled/Disabled"; without, it is an action ("Remove ... when saving").
static String toggle(const char* name, const char* label, bool on, bool danger = false, bool state = true) {
  String s = "<label class='switch-container'><span class='switch'><input type='checkbox' name='" + String(name) + "' value='1'";
  if (danger) s += " class='danger'";
  if (on) s += " checked";
  s += "><span class='slider'></span></span><span class='switch-label'>" + String(label);
  if (state) s += String(": <span class='sw-state'>") + (on ? "Enabled" : "Disabled") + "</span>";
  return s + "</span></label>";
}

// <head>, title, version line, nav and status bar: the same on every page.
static String pageStart(const char* title, const char* h1) {
  String h; h.reserve(7000);
  h += F("<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>");
  h += title;
  h += F("</title><style>");
  h += FPSTR(CSS);
  h += F("</style></head><body><h1>");
  h += h1;
  h += F("</h1><p class='page-sub'>Version: " FIRMWARE_VERSION " &middot; " BOARD_NAME " &middot; ");
  h += esc(cfg.hostname);
  h += F("</p><div class='nav'><a href='/'>Settings</a><a href='/firmware' class='warn'>Update</a></div>"
         "<div class='card status-card'><div class='status-bar'>");
  String items = hooks.statusLine(), problem;
  int p = 0;
  while (p < (int)items.length()) {
    int e = items.indexOf('\n', p); if (e < 0) e = items.length();
    String line = items.substring(p, e); p = e + 1;
    int t = line.indexOf('\t'); if (t < 0) continue;
    String label = line.substring(0, t), value = line.substring(t + 1);
    if (label == "Problem") { problem = value; continue; }
    h += "<span><span class='status-label'>" + esc(label) + "</span> <strong>" + esc(value) + "</strong></span>";
  }
  if (WiFi.isConnected()) h += "<span><span class='status-label'>Wi-Fi</span> <strong>" + String(WiFi.RSSI()) + " dBm</strong></span>";
  h += F("</div>");
  if (problem.length()) h += "<div class='status-error'>" + esc(problem) + "</div>";
  h += F("</div>");
  return h;
}

// ---------- settings page ----------
// Tabs, as on the ROR and SkyConditions setup pages. All tabs are in the page at once (switching is instant);
// the open tab is remembered (URL hash, then localStorage). Everything but Wi-Fi and the maintenance buttons is
// one form, so Save settings saves every tab. The page is sent a tab at a time rather than built as one String.
static const char* const TAB_IDS[]   = {"forecast", "location", "display", "weather", "observatory", "notifications", "device", "wifi"};
static const char* const TAB_NAMES[] = {"Forecast", "Location", "Display", "Weather", "Observatory", "Notifications", "Device", "Wi-Fi"};

static String tabOpen(const char* id) { return "<div class='tab' data-tab='" + String(id) + "'>"; }

static void handleRoot() {
  if (!authOk()) return;
  server.setContentLength(CONTENT_LENGTH_UNKNOWN);
  server.send(200, "text/html", "");
  String h = pageStart("SkyDisplay settings", "SkyDisplay");
  auto flush = [&] { server.sendContent(h); h = ""; };

  // Coming back from the HTTPS location page: ?lat=&lon=&acc= pre-fills the fields (saved only on Save).
  bool fromPhone = false; double pLat = 0, pLon = 0; int pAcc = -1;
  if (server.hasArg("lat") && server.hasArg("lon")) {
    pLat = server.arg("lat").toDouble(); pLon = server.arg("lon").toDouble();
    pAcc = server.hasArg("acc") ? server.arg("acc").toInt() : -1;
    fromPhone = pLat >= -90 && pLat <= 90 && pLon >= -180 && pLon <= 180 && !(pLat == 0 && pLon == 0);
  }
  const char* forceTab = fromPhone ? "location" : server.hasArg("po") ? "notifications" : "";

  if (server.hasArg("saved")) h += F("<div class='saved-banner'>Settings saved. Changes are applied now.</div>");
  if (server.hasArg("po")) {  // result of linking or unlinking the notifications screen
    String m = server.arg("po");
    bool ok = m == "linked" || m == "unlinked" || m == "cleared";
    h += ok ? F("<div class='saved-banner'>Notifications: ") : F("<div class='alert-banner'>Notifications: ");
    if (m == "linked") h += F("this display is now a device on your Pushover account. Turn on the screen below if it isn't.");
    else if (m == "unlinked") h += F("unlinked. The device stays listed in your Pushover account until you delete it there.");
    else if (m == "cleared") h += F("stored messages cleared.");
    else if (m == "2fa") h += F("your account uses two-factor login. Enter the code from your authenticator app with your email and password, then link again.");
    else h += esc(m);
    h += F("</div>");
  }
  h += F("<div class='tabs'>");
  for (int i = 0; i < (int)(sizeof TAB_IDS / sizeof TAB_IDS[0]); i++)
    h += "<button type='button' data-tab='" + String(TAB_IDS[i]) + "'>" + TAB_NAMES[i] + "</button>";
  h += F("</div><form id='cfg' method='post' action='/save'><input type='hidden' name='tab' id='f-tab' value='forecast'>");
  flush();

  // ---- Forecast: chart and scoring ----
  h += tabOpen("forecast");
  h += F("<div class='card'><h2>Clear Sky Chart</h2>");
  h += field("Chart ID or chart page URL", txt("chartUrl", cfg.chartUrl, NOAUTO),
             "The ID from your Dark Dragons chart link, e.g. abcde from https://cds.darkdragonsastro.com/g/abcde.html. A full link works too.");
  h += field("Check every (minutes)", num("poll", cfg.pollMinutes, 10, 240));
  h += F("</div><div class='card'><h2>Scoring</h2><p class='note'>Tonight and Tomorrow are rated for deep-sky imaging over the dark hours"
         " (after astronomical twilight, moonlit or not). GO needs a run of good hours. MAYBE: a run of 2 or more good hours,"
         " 4 or more good-or-fair hours (fair: up to 40% cloud, transparency below average or better), or one model on its own"
         " showing a clear stretch (below). NO: anything less.</p><div class='field-grid'>");
  h += field("Good hour: cloud up to (%)", num("goodCloud", cfg.goodMaxCloud, 0, 60));
  h += field("Good hour: transparency at least", "<select name='goodTrans'>" + opt(2, cfg.goodMinTrans, "Below average") + opt(3, cfg.goodMinTrans, "Average")
             + opt(4, cfg.goodMinTrans, "Above average") + opt(5, cfg.goodMinTrans, "Transparent") + "</select>");
  h += field("GO needs this many good hours in a row", num("goHours", cfg.goMinHours, 1, 12));
  h += F("</div><h3>Cloud models</h3><p class='note'>Each hour's cloud is the weighted average of the models that have data for it"
         " (HRRR stops after about two days; the others then share its weight). Weights are relative: 5, 5, 5 and 1, 1, 1 are the same;"
         " 10, 5, 5 counts RDPS as much as the other two together; 0 leaves a model out.</p><div class='field-grid tight'>");
  h += field("RDPS (Canada)", num("wRdps", cfg.wRdps, 0, 10));
  h += field("ECMWF (Europe)", num("wEcmwf", cfg.wEcmwf, 0, 10));
  h += field("HRRR (US)", num("wHrrr", cfg.wHrrr, 0, 10));
  h += F("</div><p class='note' id='wShare'></p>");
  h += field("One model alone: good hours in a row for MAYBE", num("loneHours", cfg.loneHours, 0, 12),
             "When the average rates a night NO but one model on its own shows this many good hours in a row, the night is MAYBE"
             " and the tile names the model (e.g. &quot;Clear 23&ndash;08&quot;, &quot;RDPS only, 9h&quot;). A model weighted"
             " below the heaviest needs proportionally more hours: half the weight, twice the hours. 0 = off.");
  h += F("</div></div>"
         "<script>(()=>{const n=['wRdps','wEcmwf','wHrrr'].map(k=>document.querySelector(\"[name='\"+k+\"']\")),o=document.getElementById('wShare');"
         "const u=()=>{const v=n.map(e=>Math.max(0,+e.value||0)),t=v[0]+v[1]+v[2];"
         "o.textContent=t?'Share of each hour while all three have data: RDPS '+Math.round(100*v[0]/t)+'%, ECMWF '+Math.round(100*v[1]/t)+'%, HRRR '+Math.round(100*v[2]/t)+'%.'"
         ":'All weights are 0: the models count equally.';};n.forEach(e=>e.addEventListener('input',u));u();})();</script>");
  flush();

  // ---- Location and time ----
  h += tabOpen("location");
  h += F("<div class='card'><h2>Location</h2>");
  if (fromPhone) {
    h += "<p class='note warn-text'>Filled in from your phone";
    if (pAcc >= 0) h += " (accurate to about " + String(pAcc) + " m)";
    h += F(". Press Save settings to keep it.</p>");
  }
  h += F("<div class='field-grid'>");
  h += field("Latitude", "<input type='text' name='lat' inputmode='decimal' value='" + (fromPhone ? String(pLat, 5) : (cfg.lat != 0 ? String(cfg.lat, 5) : String())) + "'>");
  h += field("Longitude", "<input type='text' name='lon' inputmode='decimal' value='" + (fromPhone ? String(pLon, 5) : (cfg.lon != 0 ? String(cfg.lon, 5) : String())) + "'>",
             "Leave both blank to use the chart's location.");
  h += F("</div><div class='row'><a class='button' id='locBtn' href='/locate'>Use my location</a></div>"
         "<small class='note' style='margin-top:6px'>Opens a secure page that asks your phone for its location. Expect a one-time"
         " &quot;not private&quot; warning (the display's own certificate); continue past it.</small>"
         "<script>document.getElementById('locBtn').href='https://'+location.hostname+'/locate';</script></div>"
         "<div class='card'><h2>Time</h2>");
  h += field("Time zone (POSIX)", "<input type='text' name='tz' list='tzs' value='" + esc(cfg.tz) + "'>"
             "<datalist id='tzs'><option value='&lt;-06&gt;6'>UTC-6 all year, no DST</option><option value='UTC0'>UTC</option>"
             "<option value='MST7MDT,M3.2.0,M11.1.0'>Mountain, with DST</option><option value='MST7'>Mountain standard, no DST</option>"
             "<option value='CST6CDT,M3.2.0,M11.1.0'>Central, with DST</option><option value='PST8PDT,M3.2.0,M11.1.0'>Pacific, with DST</option>"
             "<option value='EST5EDT,M3.2.0,M11.1.0'>Eastern, with DST</option></datalist>");
  h += F("<div class='field-grid'>");
  h += field("NTP server", txt("ntp1", cfg.ntp1, NOAUTO));
  h += field("NTP fallback (optional)", txt("ntp2", cfg.ntp2, NOAUTO));
  h += F("</div>");
  h += field("Re-sync clock every (hours)", num("ntpHours", cfg.ntpHours, 1, 24), "The status screen turns amber if no sync succeeds for 12 hours.");
  h += F("</div></div>");
  flush();

  // ---- Display ----
  h += tabOpen("display");
  h += F("<div class='card'><h2>Brightness</h2><div class='field-grid'>");
  h += field("Brightness (1-255)", num("bright", cfg.brightness, 1, 255));
  h += field("Dim brightness (1-255)", num("dimBright", cfg.dimBrightness, 1, 255), "Used when idle, at night, and when you tap the screen.");
  h += field("When idle", "<select name='idleMode'>" + opt(0, cfg.idleMode, "Stay on") + opt(1, cfg.idleMode, "Dim") + opt(2, cfg.idleMode, "Turn screen off") + "</select>");
  h += field("Idle after (minutes)", num("idleMin", cfg.idleMinutes, 1, 600), "Touch the screen to wake it.");
  h += F("</div><h3>Night</h3>");
  h += toggle("nightDim", "Dim automatically at night", cfg.nightDim);
  h += F("<div class='field-grid'>");
  h += field("Night starts (hour)", num("nightFrom", cfg.nightFrom, 0, 23));
  h += field("Night ends (hour)", num("nightTo", cfg.nightTo, 0, 23));
  h += F("</div></div><div class='card'><h2>Screens</h2><div class='field-grid'>");
  h += field("Start-up screen", "<select name='startScr'>" + opt(0, cfg.startScreen, "Clear Dark Sky") + opt(1, cfg.startScreen, "Weather")
             + opt(3, cfg.startScreen, "Observatory") + opt(4, cfg.startScreen, "Notifications") + opt(2, cfg.startScreen, "Status") + "</select>");
  h += field("Return to it after (minutes)", num("returnMin", cfg.returnMinutes, 0, 120),
             "Other screens go back to the start-up screen after this long untouched. 0 = stay put. An unacknowledged emergency notification always stays on screen. The Observatory screen, if you switch to it, stays up while a sequence is running on any rig.");
  h += field("Footer rotation (seconds)", num("footSec", cfg.footerSeconds, 2, 30));
  h += F("</div></div></div>");
  flush();

  // ---- Weather ----
  h += tabOpen("weather");
  h += F("<div class='card'><h2>Weather</h2>");
  h += field("EcoWitt gateway (optional)", txt("ecowitt", cfg.ecowittHost, NOAUTO),
             "Address of an EcoWitt gateway (e.g. GW1100, GW2000, GW3000) on this network. When set, current conditions come from it every minute,"
             " with no Weather Underground calls; the forecast still comes from Weather Underground.");
  h += field("Weather Underground station ID", txt("wuStation", cfg.wuStation, " autocapitalize='characters'"),
             "Your personal weather station ID, e.g. KCASANFR123. Used for current conditions when there's no EcoWitt gateway, and once at start-up to fill in the 24-hour trace.");
  String ph = cfg.wuKey.length() >= 4 ? "(set, ends in " + esc(cfg.wuKey.substring(cfg.wuKey.length() - 4)) + ")" : String("(not set)");
  h += field("API key", "<input type='password' name='wuKey' autocomplete='off' placeholder='" + ph + "'>",
             "From your Weather Underground account, under API Keys; needed for the forecast. Leave blank to keep the current key."
             " Each display uses about 24 calls a day with EcoWitt, about 170 without (the free limit is 1,500 a day per key).");
  h += toggle("clearWuKey", "Remove the API key when saving", false, true, false);
  h += F("</div></div>");
  flush();

  // ---- Observatory ----
  h += tabOpen("observatory");
  h += F("<div class='card'><h2>Observatory</h2>");
  h += toggle("obsEn", "Observatory screen", cfg.obsEnabled);
  h += F("<p class='note'>ASCOM Alpaca devices: write <code>host</code>, <code>host:port</code> or <code>host:port/device</code>"
         " (port 11111 and device 0 if left out; https:// for a device behind a proxy). Leave a field blank to leave it off the screen.</p><div class='field-grid'>");
  struct { const char* name; const char* label; const String* val; const char* hint; } dev[] = {
    {"oRoof", "Roof (Alpaca Dome)", &cfg.obsRoof, ""},
    {"oSafe", "Safety verdict (Alpaca SafetyMonitor)", &cfg.obsSafety, "When it reports unsafe, Llama Watch's reason is shown too."},
    {"oRain", "Rain sensor", &cfg.obsRain, "An Alpaca SafetyMonitor, or udp to use a sensor's UDP safety broadcast (udp:name picks one)."},
    {"oSky", "Sky conditions (Alpaca ObservingConditions)", &cfg.obsSky, "Cloud cover, SQM, sky brightness and sky temperature."}};
  for (auto& d : dev)
    h += field(d.label, "<input type='text' name='" + String(d.name) + "' id='" + d.name + "'" + NOAUTO + " value='" + esc(*d.val) + "'>", d.hint);
  h += F("</div><div class='row'><button type='button' id='findBtn'>Find Alpaca devices</button>"
         "<span class='note' style='margin:0' id='findMsg'>Searches this network (takes a few seconds).</span></div><div id='found' style='margin-top:8px'></div></div>"
         "<div class='card'><h2>Rigs</h2><p class='note'>Mount park sensors and safety sensors that broadcast on UDP port 23435 (Dark Dragons format) appear by themselves."
         " Rigs use NINA's Advanced API plugin: <code>host</code> or <code>host:port</code> (port 1888 if left out)."
         " A rig's park sensor is optional: the name of the sensor on its pier, as heard on the UDP broadcast (suggested as you type"
         " once heard), or an Alpaca Switch address (<code>host:port</code> or <code>host:port/device</code>; add <code>#N</code>"
         " for a switch other than 0; on means parked).</p>");
  // Rigs: one row each (name, NINA address, park sensor, Remove), plus Add rig. Rows are renumbered rN0/rH0/rP0... before saving.
  h += F("<div class='rigrow righead'><span>Name</span><span>NINA address</span><span>Park sensor (optional)</span><span></span></div><div id='rigs'>");
  const char* ROW_A = "<div class='rigrow'><input type='text' aria-label='Rig name' placeholder='e.g. East pier' value='";
  const char* ROW_B = "'><input type='text' aria-label='NINA address' placeholder='host or host:port' autocapitalize='none' autocorrect='off' spellcheck='false' value='";
  const char* ROW_P = "'><input type='text' aria-label='Park sensor' list='parkList' placeholder='Sensor name' autocapitalize='none' autocorrect='off' spellcheck='false' value='";
  const char* ROW_C = "'><button type='button' class='rm button-danger'>Remove</button></div>";
  int shown = 0;
  for (int i = 0; i < Settings::MAX_RIGS; i++) {
    if (!cfg.rigHost[i].length() && !cfg.rigName[i].length()) continue;
    h += ROW_A + esc(cfg.rigName[i]) + ROW_B + esc(cfg.rigHost[i]) + ROW_P + esc(cfg.rigPark[i]) + ROW_C; shown++;
  }
  if (!shown) h += String(ROW_A) + ROW_B + ROW_P + ROW_C;  // start with one empty row
  h += F("</div><div class='row'><button type='button' id='addRig'>Add rig</button><span class='note' style='margin:0' id='rigMax'></span></div>");
  h += "<template id='rigTpl'>" + String(ROW_A) + ROW_B + ROW_P + ROW_C + "</template>";
  {
    String heard[OBS_MAX_PARK]; int nh = obsHeardParkSensors(heard, OBS_MAX_PARK);
    h += "<datalist id='parkList'>";
    for (int i = 0; i < nh; i++) h += "<option value='" + esc(heard[i]) + "'>";
    h += "</datalist>";
  }
  h += "<script>(()=>{const MAX=" + String(Settings::MAX_RIGS) + ",list=document.getElementById('rigs'),add=document.getElementById('addRig'),note=document.getElementById('rigMax');"
       "const sync=()=>{[...list.children].forEach((r,i)=>{const [n,a,p]=r.querySelectorAll('input');n.name='rN'+i;a.name='rH'+i;p.name='rP'+i;});"
       "const full=list.children.length>=MAX;add.disabled=full;note.textContent=full?'Up to '+MAX+' rigs.':'';};"
       "list.addEventListener('click',e=>{if(e.target.classList.contains('rm')){e.target.parentElement.remove();sync();}});"
       "add.addEventListener('click',()=>{list.appendChild(document.getElementById('rigTpl').content.cloneNode(true));sync();list.lastElementChild.querySelector('input').focus();});"
       "sync();})();</script><div style='margin-top:16px'>";
  h += field("Show a finished night's run until (hour)", num("oHold", cfg.obsHoldHour, 0, 23),
             "NINA only runs while imaging. After a run the rig shows Finished (or Lost, if NINA stopped mid-sequence) until this hour, then Inactive.");
  h += F("</div></div></div>"
         "<script>document.getElementById('findBtn').addEventListener('click',async()=>{const m=document.getElementById('findMsg'),f=document.getElementById('found');"
         "m.textContent='Searching...';f.innerHTML='';try{const r=await fetch('/alpaca/discover');const l=await r.json();"
         "m.textContent=l.length?l.length+' found. Pick what each one is for, then Save settings.':'None found. Devices on another network or VLAN have to be typed in.';"
         "const use={Dome:[['oRoof','Use as roof']],SafetyMonitor:[['oSafe','Use as safety'],['oRain','Use as rain sensor']],ObservingConditions:[['oSky','Use as sky conditions']]};"
         "for(const d of l){const row=document.createElement('div');row.className='row';row.style.margin='6px 0';"
         "const t=document.createElement('span');t.textContent=d.name+' ('+d.type+') at '+d.addr;row.appendChild(t);"
         "for(const [id,lab] of (use[d.type]||[])){const b=document.createElement('button');b.type='button';b.textContent=lab;"
         "b.onclick=()=>{document.getElementById(id).value=d.addr;b.textContent='Set';};row.appendChild(b);}f.appendChild(row);}}"
         "catch(e){m.textContent='Search failed: '+e;}});</script>");
  flush();

  // ---- Notifications (unofficial Pushover Open Client) ----
  // The link fields belong to a separate form (#poLink, after the main form) through their form= attribute.
  bool poLinked = cfg.poSecret.length() && cfg.poDevice.length();
  h += tabOpen("notifications");
  h += F("<div class='card'><h2>Notifications</h2>");
  h += toggle("poEn", "Notifications screen", cfg.poEnabled);
  {
    String st;
    { DataGuard g; st = poLinked ? "Linked as <b>" + esc(cfg.poDeviceName) + "</b>, " + esc(poStateText()) : String("Not linked"); }
    h += "<table style='margin-bottom:16px'><tr><th>Pushover</th><td>" + st + "</td></tr>";
#if BOARD_HAS_SOUND
    h += "<tr><th>Buzzer</th><td>" + esc(soundStatus());
    if (soundReady() && !soundHasVolume()) h += F("<br><small style='color:#b0b0b0'>Volume needs RP2040 firmware v2 (see firmware/IndicatorRP2040).</small>");
    h += F("</td></tr>");
#endif
    h += F("</table>");
  }
  h += F("<div class='field-grid'>");
  {
    int mode = !cfg.poListen ? 0 : cfg.poAuto ? 2 : 1;
    char b[40]; snprintf(b, sizeof b, "Auto (off at %02d:00)", cfg.poAutoOff);
    String hint = "Off: disconnected from Pushover and silent; messages wait there and arrive quietly when it's back on. Auto: on, then off by itself."
                  " Also switched with the Monitoring button on the notifications screen (On, Auto, Off).";
    if (cfg.poListen && cfg.poListenUntil) {
      time_t u = cfg.poListenUntil; struct tm tmv; localtime_r(&u, &tmv); char ub[40];
      strftime(ub, sizeof ub, " Now on until %a %H:%M.", &tmv); hint += ub;
    }
    h += field("Monitoring", "<select name='poMode'>" + opt(1, mode, "On") + opt(2, mode, b) + opt(0, mode, "Off") + "</select>", hint);
  }
  {
    String o;
    for (int hr = 0; hr < 24; hr++) { char b[8]; snprintf(b, sizeof b, "%02d:00", hr); o += opt(hr, cfg.poAutoOff, b); }
    h += field("Auto turns monitoring off at", "<select name='poAutoOff'>" + o + "</select>",
               "The next time this hour comes round after switching to Auto, at least 3 hours later (Auto at 21:00 or at 10:30: off at noon the next day)."
               " Waits for any emergency to be acknowledged.");
  }
  h += field("When a message arrives", "<select name='poWake'>" + opt(0, cfg.poWake, "Count it, don't wake the screen")
             + opt(1, cfg.poWake, "High priority: wake and show it") + opt(2, cfg.poWake, "Always wake and show it") + "</select>",
             "Emergency messages stay until you tap to acknowledge them.");
#if BOARD_HAS_SOUND
  h += field("Alarm sound for", "<select name='alLevel'>" + opt(1, cfg.alarmLevel, "Emergency messages") + opt(2, cfg.alarmLevel, "High priority and emergency")
             + opt(0, cfg.alarmLevel, "Nothing (silent)") + "</select>",
             "Emergency: beep-beep every 3 s until you tap the screen (5 minutes at most). High priority: one short chime.");
  {
    int cur = cfg.soundArmed ? (soundHasVolume() ? cfg.alarmVolume : 3) : 0;
    String o = soundHasVolume() ? opt(0, cur, "Off") + opt(3, cur, "High") + opt(2, cur, "Medium") + opt(1, cur, "Low") : opt(0, cur, "Off") + opt(3, cur, "On");
    h += field("Sound", "<select name='sound'>" + o + "</select>", "Also switched with the Sound button on the notifications screen.");
  }
#endif
  h += F("</div></div>");
  if (!poLinked) {
    String def; for (char c : cfg.hostname) if (isalnum((uint8_t)c) || c == '-' || c == '_') def += c;
    h += F("<div class='card'><h2>Link to Pushover</h2><p class='note'>The display shows messages sent to your <a href='https://pushover.net'>Pushover</a>"
           " account by registering as a device on it. Pushover licenses this like a desktop client: free for 30 days, then a one-time"
           " Pushover for Desktop licence (from pushover.net) covers it. Your password is used once to log in and is not stored."
           " SkyDisplay is an unofficial Open Client, not released or supported by Pushover.</p><div class='field-grid'>");
    h += field("Pushover email", "<input form='poLink' name='email' type='email' autocomplete='username' autocapitalize='none'>");
    h += field("Password", "<input form='poLink' name='pass' type='password' autocomplete='current-password'>");
    h += field("Two-factor code (if you use it)", "<input form='poLink' name='twofa' type='text' inputmode='numeric' autocomplete='one-time-code'>");
    h += field("Device name", "<input form='poLink' name='name' type='text' maxlength='25' pattern='[A-Za-z0-9_-]{1,25}' value='" + esc(def.substring(0, 25)) + "'>",
               "How the display appears in Pushover; letters, numbers, - and _ only. Send to it by name.");
    h += F("</div><div class='row'><button type='submit' form='poLink'>Link this display</button><span class='note' style='margin:0'>Takes a few seconds.</span></div></div>");
  } else {
    h += F("<div class='card'><h2>Pushover</h2><div class='row'><button type='submit' form='poClear' class='button-danger'>Clear stored messages</button>"
           "<button type='submit' form='poUnlink' class='button-danger'>Unlink</button></div></div>");
  }
  h += F("</div>");
  flush();

  // ---- Device (settings part) ----
  h += tabOpen("device");
  h += F("<div class='card'><h2>Device</h2>");
  h += field("Network name (hostname)", txt("host", cfg.hostname, NOAUTO), "Settings page at http://NAME/ or http://NAME.local after a restart.");
  h += field("Settings page password", String("<input type='password' name='webPass' autocomplete='new-password' placeholder='") + (cfg.webPassword.length() ? "(unchanged)" : "(none)") + "'>",
             "User name is admin. Leave blank to keep the current one.");
  h += toggle("clearPass", "Remove the password when saving", false, true, false);
  h += F("</div></div>"
         "<div class='button-row' id='saveRow' style='margin:0 0 16px'><button type='submit'>Save settings</button>"
         "<span class='note' style='margin:0'>Saves every tab.</span></div></form>"
         "<form id='poLink' method='post' action='/pushover/link'></form><form id='poUnlink' method='post' action='/pushover/unlink'></form>"
         "<form id='poClear' method='post' action='/pushover/clear'></form>");

  // ---- Device (maintenance; outside the settings form) ----
  h += tabOpen("device");
  h += F("<div class='card'><h2>Maintenance</h2><div class='row'>"
         "<form method='post' action='/check'><button type='submit'>Check chart and weather now</button></form>"
         "<a class='button' href='/firmware'>Update firmware</a>"
         "<form method='post' action='/restart'><button type='submit' class='button-danger'>Restart</button></form></div></div></div>");

  // ---- Wi-Fi (outside the settings form) ----
  h += tabOpen("wifi");
  h += "<div class='card'><h2>Wi-Fi</h2><table><tr><th>Network</th><td>" + esc(WiFi.SSID()) + "</td></tr><tr><th>Signal</th><td>"
       + String(WiFi.RSSI()) + " dBm</td></tr><tr><th>IP address</th><td>" + WiFi.localIP().toString() + "</td></tr><tr><th>MAC</th><td>"
       + WiFi.macAddress() + "</td></tr></table></div>";
  h += F("<div class='card'><h2>Change network</h2><form method='post' action='/wifi'><div class='field-grid'>");
  h += field("New network name", "<input type='text' name='ssid' required>");
  h += field("Password", "<input type='password' name='pass' autocomplete='off'>");
  h += F("</div><div class='row'><button type='submit'>Connect to this network</button></div>"
         "<small class='note' style='margin-top:8px'>If it can't connect, the display opens its setup network (" SETUP_AP_NAME ") so you can try again.</small></form>"
         "<form method='post' action='/forget' style='margin-top:16px'><button class='button-danger' type='submit'>Forget Wi-Fi and open setup network</button></form></div></div>");

  // ---- Tabs and toggles ----
  h += "<script>var FORCE_TAB='" + String(forceTab) + "';</script>";
  h += F(R"JS(<script>
(function(){
  var IDS=[].map.call(document.querySelectorAll('.tabs button'),function(b){return b.getAttribute('data-tab');});
  var form=document.getElementById('cfg'), saveRow=document.getElementById('saveRow');
  function showTab(id){
    if(IDS.indexOf(id)<0) id=IDS[0];
    var inForm=false;
    document.querySelectorAll('.tab').forEach(function(t){
      var on=t.getAttribute('data-tab')===id; t.classList.toggle('active',on); if(on&&form.contains(t)) inForm=true;
    });
    document.querySelectorAll('.tabs button').forEach(function(b){b.classList.toggle('active',b.getAttribute('data-tab')===id);});
    saveRow.style.display=inForm?'':'none';
    document.getElementById('f-tab').value=id;
    try{localStorage.setItem('setupTab',id);}catch(e){}
    if(location.search||location.hash!=='#'+id) history.replaceState(null,'',location.pathname+'#'+id);
  }
  document.querySelectorAll('.tabs button').forEach(function(b){b.addEventListener('click',function(){showTab(b.getAttribute('data-tab'));});});
  var id=FORCE_TAB||location.hash.slice(1);
  if(IDS.indexOf(id)<0){try{id=localStorage.getItem('setupTab');}catch(e){id=null;}}
  showTab(id);
  // A field that fails validation on a hidden tab: open that tab so the browser can show its message.
  document.addEventListener('invalid',function(e){var t=e.target.closest('.tab');if(t&&!t.classList.contains('active'))showTab(t.getAttribute('data-tab'));},true);
  document.querySelectorAll('.switch input').forEach(function(cb){cb.addEventListener('change',function(){
    var s=cb.closest('.switch-container').querySelector('.sw-state'); if(s) s.textContent=cb.checked?'Enabled':'Disabled';});});
})();
</script></body></html>)JS");
  flush();
  server.sendContent("");
}

// Firmware update: our page layout, framing ElegantOTA's own page (/update) switched to its dark theme.
// /update, /ota/start and /ota/upload still work on their own for scripts.
static void handleFirmware() {
  if (!authOk()) return;
  String h = pageStart("SkyDisplay firmware", "Firmware update");
  h += F("<div class='card'><p class='note'>Upload a <code>.bin</code> built for the " BOARD_NAME
         " (Arduino IDE: Sketch &gt; Export Compiled Binary, the file without &quot;merged&quot; in its name). Settings are kept. The display restarts when the upload finishes.</p>"
         "<iframe id='ota' src='/update' title='Firmware upload' style='width:100%;height:480px;border:0;background:transparent;display:block' onload='otaLoaded()'></iframe></div><script>"
         "try{localStorage.setItem('theme','dark')}catch(e){}"  // ElegantOTA reads this for its dark mode
         // color-scheme must match ours, or Chromium paints an opaque white backdrop behind the frame
         "function otaLoaded(){var f=document.getElementById('ota');try{var d=f.contentDocument;d.documentElement.classList.add('dark');"
         "var st=d.createElement('style');st.textContent=':root{color-scheme:dark}html,body,body>div{background:transparent!important}';d.head.appendChild(st);}catch(e){}}"
         "setInterval(function(){var f=document.getElementById('ota');try{var h=f.contentDocument.documentElement.scrollHeight;"
         "if(h>100&&Math.abs(h-f.offsetHeight)>4)f.style.height=h+'px';}catch(e){}},500);"
         "</script></body></html>");
  server.send(200, "text/html", h);
}

static String arg(const char* n) { String v = server.arg(n); v.trim(); return v; }
static int argInt(const char* n, int lo, int hi, int def) {
  if (!server.hasArg(n) || !server.arg(n).length()) return def;
  return constrain(server.arg(n).toInt(), lo, hi);
}
static void redirect(const char* to) { server.sendHeader("Location", to); server.send(303, "text/plain", ""); }
static String urlParam(const String& v) {  // percent-encode for a query string
  String o;
  for (char c : v) { if (isalnum((uint8_t)c) || c == '-' || c == '_' || c == '.') o += c; else { char b[4]; snprintf(b, sizeof b, "%%%02X", (uint8_t)c); o += b; } }
  return o;
}

static void handleSave() {
  if (!authOk()) return;
  String oldUrl = cfg.chartUrl, oldTz = cfg.tz, oldN1 = cfg.ntp1, oldN2 = cfg.ntp2;
  int oldNtpHours = cfg.ntpHours;
  double oldLat = cfg.lat, oldLon = cfg.lon;
  if (arg("chartUrl").length()) {
    cfg.chartUrl = arg("chartUrl");
    if (cfg.chartUrl.indexOf("://") < 0) cfg.chartUrl.toLowerCase();  // bare chart IDs are lower case
  }
  cfg.pollMinutes = argInt("poll", 10, 240, cfg.pollMinutes);
  String la = arg("lat"), lo = arg("lon");
  if (la.length() && lo.length()) { cfg.lat = constrain(la.toDouble(), -90.0, 90.0); cfg.lon = constrain(lo.toDouble(), -180.0, 180.0); }
  else { cfg.lat = 0; cfg.lon = 0; }
  if (arg("tz").length()) cfg.tz = arg("tz");
  if (arg("ntp1").length()) cfg.ntp1 = arg("ntp1");
  cfg.ntp2 = arg("ntp2");
  cfg.ntpHours = argInt("ntpHours", 1, 24, cfg.ntpHours);
  cfg.brightness = argInt("bright", 1, 255, cfg.brightness);
  cfg.dimBrightness = argInt("dimBright", 1, 255, cfg.dimBrightness);
  cfg.idleMode = argInt("idleMode", 0, 2, cfg.idleMode);
  cfg.idleMinutes = argInt("idleMin", 1, 600, cfg.idleMinutes);
  cfg.nightDim = server.hasArg("nightDim");
  cfg.nightFrom = argInt("nightFrom", 0, 23, cfg.nightFrom);
  cfg.nightTo = argInt("nightTo", 0, 23, cfg.nightTo);
  cfg.footerSeconds = argInt("footSec", 2, 30, cfg.footerSeconds);
  cfg.startScreen = argInt("startScr", 0, 4, cfg.startScreen);
  cfg.returnMinutes = argInt("returnMin", 0, 120, cfg.returnMinutes);
  bool poWas = cfg.poEnabled;
  cfg.poEnabled = server.hasArg("poEn");
  cfg.poWake = argInt("poWake", 0, 2, cfg.poWake);
  bool listenWas = cfg.poListen, autoWas = cfg.poAuto; int autoOffWas = cfg.poAutoOff;
  int mode = argInt("poMode", 0, 2, !cfg.poListen ? 0 : cfg.poAuto ? 2 : 1);
  cfg.poListen = mode != 0; cfg.poAuto = mode == 2;
  cfg.poAutoOff = argInt("poAutoOff", 0, 23, cfg.poAutoOff);
  if (cfg.poListen != listenWas || cfg.poAuto != autoWas || cfg.poAutoOff != autoOffWas) poListenChanged();
#if BOARD_HAS_SOUND
  cfg.alarmLevel = argInt("alLevel", 0, 2, cfg.alarmLevel);
  if (server.hasArg("sound")) {
    int snd = argInt("sound", 0, 3, cfg.soundArmed ? cfg.alarmVolume : 0);
    cfg.soundArmed = snd > 0;
    if (snd > 0 && soundHasVolume()) cfg.alarmVolume = snd;
  }
  if (!cfg.soundArmed) soundStop();
#endif
  cfg.obsEnabled = server.hasArg("obsEn");
  cfg.obsRoof = arg("oRoof"); cfg.obsSafety = arg("oSafe"); cfg.obsRain = arg("oRain"); cfg.obsSky = arg("oSky");
  {
    int n = 0;  // rows without an address are dropped; the rest move up so the list has no gaps
    for (int i = 0; i < Settings::MAX_RIGS; i++) {
      String name = arg(("rN" + String(i)).c_str()), host = arg(("rH" + String(i)).c_str()), park = arg(("rP" + String(i)).c_str());
      if (!host.length()) continue;
      cfg.rigName[n] = name; cfg.rigHost[n] = host; cfg.rigPark[n] = park; n++;
    }
    for (int i = n; i < Settings::MAX_RIGS; i++) { cfg.rigName[i] = ""; cfg.rigHost[i] = ""; cfg.rigPark[i] = ""; }
  }
  cfg.obsHoldHour = argInt("oHold", 0, 23, cfg.obsHoldHour);
  cfg.goodMaxCloud = argInt("goodCloud", 0, 60, cfg.goodMaxCloud);
  cfg.goodMinTrans = argInt("goodTrans", 2, 5, cfg.goodMinTrans);
  cfg.goMinHours = argInt("goHours", 1, 12, cfg.goMinHours);
  cfg.wRdps = argInt("wRdps", 0, 10, cfg.wRdps);
  cfg.wEcmwf = argInt("wEcmwf", 0, 10, cfg.wEcmwf);
  cfg.wHrrr = argInt("wHrrr", 0, 10, cfg.wHrrr);
  cfg.loneHours = argInt("loneHours", 0, 12, cfg.loneHours);
  if (arg("wuStation").length()) { cfg.wuStation = arg("wuStation"); cfg.wuStation.toUpperCase(); }
  if (server.hasArg("ecowitt")) cfg.ecowittHost = arg("ecowitt");
  if (server.hasArg("clearWuKey")) cfg.wuKey = "";
  else if (arg("wuKey").length()) cfg.wuKey = arg("wuKey");
  if (arg("host").length()) cfg.hostname = arg("host");
  if (server.hasArg("clearPass")) cfg.webPassword = "";
  else if (server.arg("webPass").length()) cfg.webPassword = server.arg("webPass");
  settingsSave();
  if (cfg.obsEnabled) obsBegin();
  if (cfg.poEnabled != poWas || cfg.poListen != listenWas) poRestart();
  if (!cfg.poListen) soundStop();
  bool chartChanged = cfg.chartUrl != oldUrl;
  bool timeChanged = cfg.tz != oldTz || cfg.ntp1 != oldN1 || cfg.ntp2 != oldN2 || cfg.ntpHours != oldNtpHours
                  || cfg.lat != oldLat || cfg.lon != oldLon;
  hooks.applySettings(chartChanged, timeChanged);
  String tab; for (char c : server.arg("tab")) if (isalnum((uint8_t)c) || c == '-') tab += c;  // back to the same tab
  redirect(("/?saved=1" + (tab.length() ? "#" + tab : String())).c_str());
}

static void handleWifi() {
  if (!authOk()) return;
  String ssid = arg("ssid"), pass = server.arg("pass");
  if (!ssid.length()) { redirect("/"); return; }
  server.send(200, "text/html", "<!doctype html><meta name='viewport' content='width=device-width'><body style='font-family:Arial,sans-serif;background:#1a1a2e;color:#e0e0e0;padding:20px'>"
              "Switching to <b>" + esc(ssid) + "</b>. The display restarts; if it can't connect, join the <b>" SETUP_AP_NAME "</b> network to set Wi-Fi again.</body>");
  delay(500);
  WiFi.persistent(true);
  WiFi.disconnect(false, false);
  WiFi.begin(ssid.c_str(), pass.c_str());  // saves the new credentials
  delay(1500);
  ESP.restart();
}

static void handleForget() {
  if (!authOk()) return;
  server.send(200, "text/plain", "Wi-Fi forgotten. Join the " SETUP_AP_NAME " network to set it up again.");
  delay(500);
  WiFiManager wm; wm.resetSettings();
  ESP.restart();
}

void webBegin(const WebHooks& h) {
  hooks = h;
  if (MDNS.begin(cfg.hostname.c_str())) MDNS.addService("http", "tcp", 80);
  server.on("/", HTTP_GET, handleRoot);
  server.on("/save", HTTP_POST, handleSave);
  server.on("/wifi", HTTP_POST, handleWifi);
  server.on("/forget", HTTP_POST, handleForget);
  server.on("/check", HTTP_POST, [] { if (!authOk()) return; hooks.checkNow(); redirect("/#device"); });
  // Notifications: link this display to a Pushover account (the password is passed on once, never stored), unlink, clear.
  server.on("/pushover/link", HTTP_POST, [] {
    if (!authOk()) return;
    String name = server.arg("name"); name.trim();
    if (!name.length()) name = cfg.hostname;
    String r = poLink(server.arg("email"), server.arg("pass"), server.arg("twofa"), name.substring(0, 25));
    redirect(("/?po=" + urlParam(r.length() ? r : String("linked"))).c_str());
  });
  server.on("/pushover/unlink", HTTP_POST, [] { if (!authOk()) return; poUnlink(); redirect("/?po=unlinked"); });
  server.on("/pushover/clear", HTTP_POST, [] { if (!authOk()) return; poClear(); redirect("/?po=cleared"); });
  server.on("/restart", HTTP_POST, [] { if (!authOk()) return; server.send(200, "text/plain", "Restarting..."); delay(500); ESP.restart(); });
  // Firmware upload (ElegantOTA at /update, framed by /firmware). Same password as the settings page (user admin), if set.
  server.on("/firmware", HTTP_GET, handleFirmware);
  // Raw RGB565 dump of the screen (same format as the serial 's' command; tools/shot_to_png.py converts it).
  // ?screen=0..3 switches the display to that screen first.
  server.on("/screenshot", HTTP_GET, [] {
    if (!authOk()) return;
    if (server.hasArg("screen")) hooks.showScreen(server.arg("screen").toInt());
    WiFiClient cl = server.client();
    cl.print("HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n");
    uiScreenshot(cl);
    cl.stop();
  });
  // Why the board last restarted, and the crash dump the core saves to flash (task, exception, backtrace; decode the
  // addresses with addr2line against the same build's ELF). ?clear=1 erases the stored dump.
  server.on("/crash", HTTP_GET, [] {
    if (!authOk()) return;
    if (server.hasArg("clear")) { esp_core_dump_image_erase(); server.send(200, "text/plain", "Crash dump erased\n"); return; }
    if (server.hasArg("raw")) {  // the whole stored dump, for esp-coredump or a parser on the PC
      size_t addr = 0, size = 0;
      if (esp_core_dump_image_get(&addr, &size) != ESP_OK || !size) { server.send(404, "text/plain", "No crash dump stored\n"); return; }
      WiFiClient cl = server.client();
      cl.print("HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nContent-Length: " + String(size) + "\r\nConnection: close\r\n\r\n");
      static uint8_t buf[1024];
      for (size_t off = 0; off < size; off += sizeof buf) {
        size_t n = min(sizeof buf, size - off);
        if (esp_flash_read(nullptr, buf, addr + off, n) != ESP_OK) break;
        cl.write(buf, n);
      }
      cl.stop();
      return;
    }
    static const char* R[] = {"unknown", "power-on", "external", "software", "panic", "interrupt watchdog", "task watchdog",
                              "other watchdog", "deep sleep", "brownout", "SDIO", "USB", "JTAG", "eFuse", "power glitch", "CPU lock-up"};
    int rr = (int)esp_reset_reason();
    String o = "Firmware " FIRMWARE_VERSION ", up " + String(millis() / 1000) + " s, last restart: " +
               (rr >= 0 && rr < (int)(sizeof R / sizeof R[0]) ? R[rr] : "?") + " (" + String(rr) + ")\n";
    o += "Heap free " + String(ESP.getFreeHeap()) + " (min " + String(ESP.getMinFreeHeap()) + "), largest internal block " +
         String(heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT)) + ", internal free " +
         String(heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT)) + " (min " +
         String(heap_caps_get_minimum_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT)) + ")\nStack never used (bytes):";
    for (const char* t : {"po", "net", "loopTask", "touch"}) {
      TaskHandle_t h = xTaskGetHandle(t);
      if (h) o += String(" ") + t + " " + String(uxTaskGetStackHighWaterMark(h));
    }
    o += "\n";
    if (esp_core_dump_image_check() != ESP_OK) o += "No crash dump stored\n";
    else {
      esp_core_dump_summary_t* sm = (esp_core_dump_summary_t*)ps_malloc(sizeof(esp_core_dump_summary_t));
      if (sm && esp_core_dump_get_summary(sm) == ESP_OK) {
        char b[24];
        o += "Crash dump: task '" + String(sm->exc_task) + "'";
        snprintf(b, sizeof b, " PC 0x%08lx", (unsigned long)sm->exc_pc); o += b;
        o += ", exception cause " + String(sm->ex_info.exc_cause);
        snprintf(b, sizeof b, ", vaddr 0x%08lx", (unsigned long)sm->ex_info.exc_vaddr); o += b;
        o += "\nELF SHA-256 " + String((const char*)sm->app_elf_sha256) + "\nBacktrace:";
        for (uint32_t i = 0; i < sm->exc_bt_info.depth && i < 16; i++) { snprintf(b, sizeof b, " 0x%08lx", (unsigned long)sm->exc_bt_info.bt[i]); o += b; }
        if (sm->exc_bt_info.corrupted) o += " (corrupted)";
        o += "\n";
      } else o += "Crash dump stored but unreadable\n";
      free(sm);
    }
    server.send(200, "text/plain", o);
  });
  server.on("/alpaca/discover", HTTP_GET, [] { if (!authOk()) return; server.send(200, "application/json", obsDiscoverJson()); });
  ElegantOTA.begin(&server);
  if (cfg.webPassword.length()) ElegantOTA.setAuth("admin", cfg.webPassword.c_str());
  ElegantOTA.onStart([] {
    updating = true;
    Serial.println("[ota] update started");
    uiMessage("Updating firmware", "Receiving the new firmware...", "Keep the display plugged in.");
#if BLANK_DURING_FLASH_WRITES
    uiSetBacklight(0);  // the picture tears while flash is written; the browser shows the progress instead
#endif
  });
  ElegantOTA.onProgress([](size_t done, size_t) {
    static uint32_t lastLog = 0;
    if (millis() - lastLog > 2000) { lastLog = millis(); Serial.printf("[ota] %u KB\n", (unsigned)(done / 1024)); }
  });
  ElegantOTA.onEnd([](bool ok) {
    Serial.printf("[ota] update %s\n", ok ? "finished, restarting" : "FAILED");
#if BLANK_DURING_FLASH_WRITES
    // The panel's refresh lost its timing during the flash writes and only a restart puts it right,
    // so restart either way (after a failure, the current firmware simply starts again).
    if (!ok) ESP.restart();
#endif
    if (ok) uiMessage("Update finished", "Restarting...");
    else { uiMessage("Update failed", "The current firmware is still installed."); updating = false; }
  });
  server.onNotFound([] { server.send(404, "text/plain", "Not found"); });
  server.begin();
  Serial.printf("[web] settings at http://%s.local/ and http://%s/\n", cfg.hostname.c_str(), WiFi.localIP().toString().c_str());
}

void webLoop() { server.handleClient(); ElegantOTA.loop(); }
bool webUpdating() { return updating; }
