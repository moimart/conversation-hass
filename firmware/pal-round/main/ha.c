// Home Assistant pages. The server turns a dashboard into pages of widgets
// (/api/device/pages → [{title, widgets:[{e, k, i, n?}]}]); each page is a
// tile right of the home screen. Live state arrives on the socket (ha_states /
// ha_state for the retained entities); actions go to /api/ha/service.
//
// Kinds: light, toggle, cover, lock, action (scene/script/button), sensor →
// round tiles, 4 to a page (tap = toggle/run, long-press a light/cover = a
// brightness/position dial). climate, media, weather → a whole page.
// Device controls (≤3 entities picked in the phone app instead of a dashboard)
// add two whole-page kinds: lightpage (on/off, brightness, colour temperature,
// colour on one dial) and coverpage (position dial + open/stop/close).
#include <math.h>
#include <string.h>
#include "app.h"
#include "esp_log.h"

static const char *TAG = "ha";

#define MAX_W 64

typedef struct {
    char e[64];
    char kind[12];
    uint32_t icon;
    char name[44];
    lv_obj_t *tile, *ic, *lname, *lstate;
    lv_obj_t *arc, *big, *sub, *btn_play;   // big widgets
    lv_obj_t *segs, *pwr, *swatch, *chip[3], *pill;  // lightpage / climate mode
    uint8_t mode, modes;                    // lightpage: LM_* dial mode, supported (bit per LM_*)
} widget_t;

enum { LM_BRI, LM_TEMP, LM_COLOR };
#define N_SEG 27                            // 270° dial track in 10° segments (temperature / colour)

static widget_t s_w[MAX_W];
static int s_n;
static int s_pages;
static cJSON *s_states;      // entity_id -> state object
static lv_obj_t *s_dial;     // brightness/position modal

static widget_t *find(const char *e)
{
    for (int i = 0; i < s_n; i++)
        if (!strcmp(s_w[i].e, e)) return &s_w[i];
    return NULL;
}

static cJSON *state_of(const char *e) { return s_states ? cJSON_GetObjectItem(s_states, e) : NULL; }

static const char *st_str(cJSON *s) { return s ? cJSON_GetStringValue(cJSON_GetObjectItem(s, "state")) : NULL; }

static cJSON *attr(cJSON *s, const char *k) { return s ? cJSON_GetObjectItem(cJSON_GetObjectItem(s, "attributes"), k) : NULL; }

static bool is_on(const widget_t *w, cJSON *s)
{
    const char *v = st_str(s);
    if (!v) return false;
    if (!strcmp(w->kind, "lock")) return !strcmp(v, "unlocked") || !strcmp(v, "open");
    if (!strcmp(w->kind, "cover")) return !strcmp(v, "open") || !strcmp(v, "opening");
    return !strcmp(v, "on") || !strcmp(v, "playing") || !strcmp(v, "home") || !strcmp(v, "heat") ||
           !strcmp(v, "cool") || !strcmp(v, "auto") || !strcmp(v, "cleaning");
}

static void fmt_number(const char *v, char *out, size_t n)
{
    char *end;
    double d = strtod(v, &end);
    if (end != v && *end == 0) {
        if (fabs(d - round(d)) < 0.05) snprintf(out, n, "%.0f", d);
        else snprintf(out, n, "%.1f", d);
    } else {
        strlcpy(out, v, n);
        if (out[0] >= 'a' && out[0] <= 'z') out[0] -= 32;  // "on" → "On"
        for (char *p = out; *p; p++) if (*p == '_') *p = ' ';
    }
}

static void state_text(const widget_t *w, cJSON *s, char *out, size_t n)
{
    const char *v = st_str(s);
    if (!v) { strlcpy(out, "—", n); return; }
    if (!strcmp(v, "unavailable") || !strcmp(v, "unknown")) { strlcpy(out, "Unavailable", n); return; }
    if (!strcmp(w->kind, "light") && !strcmp(v, "on")) {
        cJSON *b = attr(s, "brightness");
        if (cJSON_IsNumber(b)) { snprintf(out, n, "On · %d%%", (int)lround(b->valuedouble * 100 / 255)); return; }
    }
    if (!strcmp(w->kind, "action")) { strlcpy(out, "Tap to run", n); return; }
    char num[32];
    fmt_number(v, num, sizeof(num));
    const char *unit = cJSON_GetStringValue(attr(s, "unit_of_measurement"));
    if (unit) snprintf(out, n, "%s %s", num, unit);
    else strlcpy(out, num, n);
}

static const char *display_name(const widget_t *w, cJSON *s)
{
    if (w->name[0]) return w->name;
    const char *f = cJSON_GetStringValue(attr(s, "friendly_name"));
    return f ? f : w->e;
}

static bool big_kind(const char *k)
{
    return !strcmp(k, "climate") || !strcmp(k, "media") || !strcmp(k, "weather") ||
           !strcmp(k, "lightpage") || !strcmp(k, "coverpage");
}

static bool dragging(const widget_t *w) { return w->arc && lv_obj_has_state(w->arc, LV_STATE_PRESSED); }

// --- weather icons -----------------------------------------------------------------

static uint32_t weather_icon(const char *c)
{
    if (!c) return ICON_WEATHER_PARTLY_CLOUDY;
    static const struct { const char *c; uint32_t i; } map[] = {
        {"sunny", ICON_WEATHER_SUNNY}, {"clear-night", ICON_WEATHER_NIGHT}, {"partlycloudy", ICON_WEATHER_PARTLY_CLOUDY},
        {"cloudy", ICON_WEATHER_CLOUDY}, {"rainy", ICON_WEATHER_RAINY}, {"pouring", ICON_WEATHER_POURING},
        {"snowy", ICON_WEATHER_SNOWY}, {"snowy-rainy", ICON_WEATHER_SNOWY_RAINY}, {"lightning", ICON_WEATHER_LIGHTNING},
        {"lightning-rainy", ICON_WEATHER_LIGHTNING_RAINY}, {"fog", ICON_WEATHER_FOG}, {"hail", ICON_WEATHER_HAIL},
        {"windy", ICON_WEATHER_WINDY}, {"windy-variant", ICON_WEATHER_WINDY}, {"exceptional", ICON_ALERT_CIRCLE_OUTLINE},
    };
    for (size_t i = 0; i < sizeof(map) / sizeof(map[0]); i++)
        if (!strcmp(map[i].c, c)) return map[i].i;
    return ICON_WEATHER_PARTLY_CLOUDY;
}

uint32_t ha_weather_icon(const char *condition) { return weather_icon(condition); }

// --- refresh -------------------------------------------------------------------------

static void light_refresh(widget_t *w, cJSON *s);
static void cover_refresh(widget_t *w, cJSON *s);
static void climate_mode(lv_event_t *e);

static void refresh(widget_t *w)
{
    cJSON *s = state_of(w->e);
    char buf[64], ic[6];
    bool on = is_on(w, s);
    if (w->lname) lv_label_set_text(w->lname, display_name(w, s));
    if (!strcmp(w->kind, "lightpage")) { light_refresh(w, s); return; }
    if (!strcmp(w->kind, "coverpage")) { cover_refresh(w, s); return; }
    if (!strcmp(w->kind, "climate")) {
        cJSON *cur = attr(s, "current_temperature"), *tgt = attr(s, "temperature");
        cJSON *lo = attr(s, "min_temp"), *hi = attr(s, "max_temp");
        if (!dragging(w)) {
            if (cJSON_IsNumber(lo) && cJSON_IsNumber(hi))
                lv_arc_set_range(w->arc, (int)(lo->valuedouble * 2), (int)(hi->valuedouble * 2));
            if (cJSON_IsNumber(tgt)) {
                lv_arc_set_value(w->arc, (int)lround(tgt->valuedouble * 2));
                snprintf(buf, sizeof(buf), "%.1f°", tgt->valuedouble);
                lv_label_set_text(w->big, buf);
            } else {
                lv_label_set_text(w->big, "—");
            }
        }
        const char *mode = st_str(s);
        if (cJSON_IsNumber(cur)) snprintf(buf, sizeof(buf), "%.1f° now", cur->valuedouble);
        else buf[0] = 0;
        lv_label_set_text(w->sub, buf);
        if (w->pill) {   // hvac mode, tap to cycle
            char m[24];
            fmt_number(mode ? mode : "—", m, sizeof(m));
            if (!strcmp(m, "Heat cool")) strcpy(m, "Heat/cool");
            lv_label_set_text(lv_obj_get_child(w->pill, 0), m);
            bool off = !mode || !strcmp(mode, "off");
            lv_obj_set_style_bg_color(w->pill, off ? lv_color_hex(0x26262c) : g_theme.accent, 0);
            lv_obj_set_style_text_color(lv_obj_get_child(w->pill, 0), off ? g_theme.text : lv_color_hex(0x0a0a0c), 0);
            lv_obj_set_style_arc_color(w->arc, off ? g_theme.text_dim : g_theme.accent, LV_PART_INDICATOR);
        }
        return;
    }
    if (!strcmp(w->kind, "media")) {
        const char *title = cJSON_GetStringValue(attr(s, "media_title"));
        const char *artist = cJSON_GetStringValue(attr(s, "media_artist"));
        lv_label_set_text(w->big, title ? title : (st_str(s) ? st_str(s) : "—"));
        lv_label_set_text(w->sub, artist ? artist : "");
        lv_label_set_text(lv_obj_get_child(w->btn_play, 0),
                          mdi(st_str(s) && !strcmp(st_str(s), "playing") ? ICON_PAUSE : ICON_PLAY, ic));
        cJSON *vol = attr(s, "volume_level");
        if (cJSON_IsNumber(vol) && !dragging(w)) lv_arc_set_value(w->arc, (int)lround(vol->valuedouble * 100));
        return;
    }
    if (!strcmp(w->kind, "weather")) {
        cJSON *t = attr(s, "temperature");
        const char *unit = cJSON_GetStringValue(attr(s, "temperature_unit"));
        if (cJSON_IsNumber(t)) snprintf(buf, sizeof(buf), "%.0f%s", t->valuedouble, unit ? unit : "°");
        else strlcpy(buf, "—", sizeof(buf));
        lv_label_set_text(w->big, buf);
        lv_label_set_text(w->ic, mdi(weather_icon(st_str(s)), ic));
        cJSON *h = attr(s, "humidity"), *wind = attr(s, "wind_speed");
        char cond[32];
        fmt_number(st_str(s) ? st_str(s) : "", cond, sizeof(cond));
        if (!strcmp(cond, "Partlycloudy")) strcpy(cond, "Partly cloudy");
        snprintf(buf, sizeof(buf), "%s · %d%% · %.0f %s", cond, cJSON_IsNumber(h) ? h->valueint : 0,
                 cJSON_IsNumber(wind) ? wind->valuedouble : 0.0,
                 cJSON_GetStringValue(attr(s, "wind_speed_unit")) ? cJSON_GetStringValue(attr(s, "wind_speed_unit")) : "");
        lv_label_set_text(w->sub, buf);
        return;
    }
    // tiles
    state_text(w, s, buf, sizeof(buf));
    lv_label_set_text(w->lstate, buf);
    bool interactive = strcmp(w->kind, "sensor") != 0;
    lv_obj_set_style_bg_color(w->tile, on ? g_theme.accent : lv_color_hex(0x1c1c22), 0);
    lv_obj_set_style_bg_opa(w->tile, on ? LV_OPA_80 : LV_OPA_COVER, 0);
    lv_color_t fg = on ? lv_color_hex(0x0a0a0c) : g_theme.text;
    lv_obj_set_style_text_color(w->lname, fg, 0);
    lv_obj_set_style_text_color(w->lstate, on ? lv_color_hex(0x202024) : g_theme.text_dim, 0);
    lv_obj_set_style_text_color(w->ic, on ? lv_color_hex(0x0a0a0c) : (interactive ? g_theme.accent : g_theme.text_dim), 0);
}

static void refresh_all(void)
{
    for (int i = 0; i < s_n; i++) refresh(&s_w[i]);
}

// --- actions -----------------------------------------------------------------------------

static void toggle(widget_t *w)
{
    const char *domain_end = strchr(w->e, '.');
    char domain[24];
    size_t dl = domain_end ? (size_t)(domain_end - w->e) : 0;
    if (dl >= sizeof(domain)) dl = sizeof(domain) - 1;
    memcpy(domain, w->e, dl);
    domain[dl] = 0;
    cJSON *s = state_of(w->e);
    if (!strcmp(w->kind, "action")) {
        const char *svc = !strcmp(domain, "button") || !strcmp(domain, "input_button") ? "press" : "turn_on";
        pal_call_service(domain, svc, w->e, NULL);
        ui_toast("Done");
        return;
    }
    if (!strcmp(w->kind, "lock")) {
        pal_call_service("lock", is_on(w, s) ? "lock" : "unlock", w->e, NULL);
        return;
    }
    if (!strcmp(w->kind, "cover")) {
        pal_call_service("cover", "toggle", w->e, NULL);
        return;
    }
    if (!strcmp(w->kind, "sensor")) return;
    pal_call_service("homeassistant", "toggle", w->e, NULL);
    // optimistic flip until HA reports back
    if (s) {
        cJSON *st = cJSON_GetObjectItem(s, "state");
        if (cJSON_IsString(st)) cJSON_SetValuestring(st, is_on(w, s) ? "off" : "on");
        refresh(w);
    }
}

static void tile_cb(lv_event_t *e)
{
    widget_t *w = lv_event_get_user_data(e);
    ui_activity();
    toggle(w);
}

static void dial_close(lv_event_t *e)
{
    if (s_dial) {
        lv_obj_delete_async(s_dial);
        s_dial = NULL;
    }
}

static void dial_release(lv_event_t *e)
{
    widget_t *w = lv_event_get_user_data(e);
    lv_obj_t *arc = lv_event_get_target(e);
    int v = lv_arc_get_value(arc);
    cJSON *d = cJSON_CreateObject();
    if (!strcmp(w->kind, "light")) {
        cJSON_AddNumberToObject(d, "brightness_pct", v);
        pal_call_service("light", "turn_on", w->e, d);
    } else {
        cJSON_AddNumberToObject(d, "position", v);
        pal_call_service("cover", "set_cover_position", w->e, d);
    }
}

static void dial_changed(lv_event_t *e)
{
    lv_obj_t *arc = lv_event_get_target(e);
    lv_obj_t *lbl = lv_event_get_user_data(e);
    lv_label_set_text_fmt(lbl, "%d%%", (int)lv_arc_get_value(arc));
    ui_activity();
}

static void open_dial(widget_t *w)
{
    cJSON *s = state_of(w->e);
    int v = 0;
    if (!strcmp(w->kind, "light")) {
        cJSON *b = attr(s, "brightness");
        v = cJSON_IsNumber(b) && is_on(w, s) ? (int)lround(b->valuedouble * 100 / 255) : 0;
    } else {
        cJSON *p = attr(s, "current_position");
        v = cJSON_IsNumber(p) ? p->valueint : 0;
    }
    s_dial = lv_obj_create(lv_layer_top());
    lv_obj_remove_style_all(s_dial);
    lv_obj_set_size(s_dial, LV_PCT(100), LV_PCT(100));
    lv_obj_set_style_bg_color(s_dial, lv_color_black(), 0);
    lv_obj_set_style_bg_opa(s_dial, LV_OPA_COVER, 0);
    lv_obj_t *arc = lv_arc_create(s_dial);
    lv_obj_set_size(arc, S(420), S(420));
    lv_obj_center(arc);
    lv_arc_set_rotation(arc, 135);
    lv_arc_set_bg_angles(arc, 0, 270);
    lv_arc_set_range(arc, 0, 100);
    lv_arc_set_value(arc, v);
    lv_obj_set_style_arc_width(arc, S(26), LV_PART_MAIN);
    lv_obj_set_style_arc_width(arc, S(26), LV_PART_INDICATOR);
    lv_obj_set_style_arc_color(arc, g_theme.accent, LV_PART_INDICATOR);
    lv_obj_set_style_arc_color(arc, lv_color_hex(0x26262c), LV_PART_MAIN);
    lv_obj_set_style_bg_color(arc, lv_color_white(), LV_PART_KNOB);
    ui_no_swipe(arc);
    lv_obj_t *pct = lv_label_create(s_dial);
    lv_obj_set_style_text_font(pct, g_fonts.text40, 0);
    lv_obj_set_style_text_color(pct, g_theme.text, 0);
    lv_label_set_text_fmt(pct, "%d%%", v);
    lv_obj_align(pct, LV_ALIGN_CENTER, 0, S(-10));
    lv_obj_t *nm = lv_label_create(s_dial);
    lv_obj_set_style_text_font(nm, g_fonts.text16, 0);
    lv_obj_set_style_text_color(nm, g_theme.text_dim, 0);
    lv_label_set_text(nm, display_name(w, s));
    lv_obj_align(nm, LV_ALIGN_CENTER, 0, S(36));
    lv_obj_t *close = lv_button_create(s_dial);
    lv_obj_set_size(close, S(72), S(72));
    lv_obj_align(close, LV_ALIGN_BOTTOM_MID, 0, S(-18));
    lv_obj_set_style_radius(close, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(close, lv_color_hex(0x26262c), 0);
    lv_obj_t *x = lv_label_create(close);
    char ic[6];
    lv_obj_set_style_text_font(x, g_fonts.icon34, 0);
    lv_label_set_text(x, mdi(ICON_CHECK, ic));
    lv_obj_center(x);
    lv_obj_add_event_cb(close, dial_close, LV_EVENT_CLICKED, NULL);
    lv_obj_add_event_cb(arc, dial_changed, LV_EVENT_VALUE_CHANGED, pct);
    lv_obj_add_event_cb(arc, dial_release, LV_EVENT_RELEASED, w);
}

static void tile_long(lv_event_t *e)
{
    widget_t *w = lv_event_get_user_data(e);
    ui_activity();
    if (!strcmp(w->kind, "light") || !strcmp(w->kind, "cover")) {
        lv_obj_add_state(w->tile, LV_STATE_DISABLED);  // swallow the click that follows
        lv_obj_remove_state(w->tile, LV_STATE_DISABLED);
        open_dial(w);
    }
}

static void climate_release(lv_event_t *e)
{
    widget_t *w = lv_event_get_user_data(e);
    cJSON *d = cJSON_CreateObject();
    cJSON_AddNumberToObject(d, "temperature", lv_arc_get_value(w->arc) / 2.0);
    pal_call_service("climate", "set_temperature", w->e, d);
}

static void climate_changed(lv_event_t *e)
{
    widget_t *w = lv_event_get_user_data(e);
    char b[16];
    snprintf(b, sizeof(b), "%.1f°", lv_arc_get_value(w->arc) / 2.0);
    lv_label_set_text(w->big, b);
    ui_activity();
}

static void media_btn(lv_event_t *e)
{
    widget_t *w = lv_event_get_user_data(e);
    const char *svc = lv_obj_get_user_data(lv_event_get_target(e));
    ui_activity();
    pal_call_service("media_player", svc, w->e, NULL);
}

static void media_vol(lv_event_t *e)
{
    widget_t *w = lv_event_get_user_data(e);
    cJSON *d = cJSON_CreateObject();
    cJSON_AddNumberToObject(d, "volume_level", lv_arc_get_value(w->arc) / 100.0);
    pal_call_service("media_player", "volume_set", w->e, d);
}

// --- building ----------------------------------------------------------------------------

static lv_obj_t *label(lv_obj_t *p, const lv_font_t *f, lv_color_t c)
{
    lv_obj_t *l = lv_label_create(p);
    lv_obj_set_style_text_font(l, f, 0);
    lv_obj_set_style_text_color(l, c, 0);
    lv_obj_set_style_text_align(l, LV_TEXT_ALIGN_CENTER, 0);
    return l;
}

static void build_tile(lv_obj_t *page, widget_t *w, int cx, int cy, int sz)
{
    char ic[6];
    w->tile = lv_button_create(page);
    lv_obj_set_size(w->tile, sz, sz);
    lv_obj_set_pos(w->tile, cx - sz / 2, cy - sz / 2);
    lv_obj_set_style_radius(w->tile, sz / 4, 0);
    lv_obj_set_style_shadow_width(w->tile, 0, 0);
    lv_obj_set_style_pad_all(w->tile, S(8), 0);
    lv_obj_add_flag(w->tile, LV_OBJ_FLAG_EVENT_BUBBLE);  // swipes still reach the tileview
    w->ic = label(w->tile, sz >= S(180) ? g_fonts.icon56 : g_fonts.icon34, g_theme.accent);
    lv_label_set_text(w->ic, mdi(w->icon, ic));
    lv_obj_align(w->ic, LV_ALIGN_TOP_MID, 0, sz / 14);
    w->lname = label(w->tile, g_fonts.text16, g_theme.text);
    lv_obj_set_width(w->lname, sz - S(16));
    lv_label_set_long_mode(w->lname, LV_LABEL_LONG_DOT);
    lv_obj_set_height(w->lname, S(42));
    lv_obj_align(w->lname, LV_ALIGN_CENTER, 0, sz / 10);
    w->lstate = label(w->tile, g_fonts.text16, g_theme.text_dim);
    lv_obj_set_width(w->lstate, sz - S(16));
    lv_label_set_long_mode(w->lstate, LV_LABEL_LONG_DOT);
    lv_obj_align(w->lstate, LV_ALIGN_BOTTOM_MID, 0, -sz / 16);
    lv_obj_add_event_cb(w->tile, tile_cb, LV_EVENT_SHORT_CLICKED, w);
    lv_obj_add_event_cb(w->tile, tile_long, LV_EVENT_LONG_PRESSED, w);
}

static lv_obj_t *page_arc(lv_obj_t *page, int lo, int hi)
{
    lv_obj_t *arc = lv_arc_create(page);
    lv_obj_set_size(arc, S(430), S(430));
    lv_obj_center(arc);
    lv_arc_set_rotation(arc, 135);
    lv_arc_set_bg_angles(arc, 0, 270);
    lv_arc_set_range(arc, lo, hi);
    lv_obj_set_style_arc_width(arc, S(18), LV_PART_MAIN);
    lv_obj_set_style_arc_width(arc, S(18), LV_PART_INDICATOR);
    lv_obj_set_style_arc_color(arc, lv_color_hex(0x26262c), LV_PART_MAIN);
    lv_obj_set_style_arc_color(arc, g_theme.accent, LV_PART_INDICATOR);
    lv_obj_set_style_bg_color(arc, lv_color_white(), LV_PART_KNOB);
    lv_obj_set_style_pad_all(arc, S(4), LV_PART_KNOB);
    ui_no_swipe(arc);
    return arc;
}

static void build_big(lv_obj_t *page, widget_t *w)
{
    char ic[6];
    if (!strcmp(w->kind, "climate")) {
        w->arc = page_arc(page, 14, 60);
        lv_obj_add_event_cb(w->arc, climate_changed, LV_EVENT_VALUE_CHANGED, w);
        lv_obj_add_event_cb(w->arc, climate_release, LV_EVENT_RELEASED, w);
        w->ic = label(page, g_fonts.icon34, g_theme.accent);
        lv_label_set_text(w->ic, mdi(w->icon, ic));
        lv_obj_align(w->ic, LV_ALIGN_CENTER, 0, S(-92));
        w->big = label(page, g_fonts.clock, g_theme.text);
        lv_obj_align(w->big, LV_ALIGN_CENTER, 0, S(-16));
        w->sub = label(page, g_fonts.text16, g_theme.text_dim);
        lv_obj_align(w->sub, LV_ALIGN_CENTER, 0, S(40));
        w->lname = label(page, g_fonts.text20, g_theme.text);
        lv_obj_set_width(w->lname, S(260));
        lv_label_set_long_mode(w->lname, LV_LABEL_LONG_DOT);
        lv_obj_align(w->lname, LV_ALIGN_CENTER, 0, S(80));
        if (!strncmp(w->e, "climate.", 8)) {   // not water_heater: no hvac_modes
            w->pill = lv_button_create(page);
            lv_obj_set_size(w->pill, S(150), S(50));
            lv_obj_align(w->pill, LV_ALIGN_CENTER, 0, S(140));
            lv_obj_set_style_radius(w->pill, S(25), 0);
            lv_obj_set_style_shadow_width(w->pill, 0, 0);
            lv_obj_t *pl = label(w->pill, g_fonts.text20, g_theme.text);
            lv_obj_center(pl);
            lv_obj_add_event_cb(w->pill, climate_mode, LV_EVENT_CLICKED, w);
        }
    } else if (!strcmp(w->kind, "media")) {
        w->arc = page_arc(page, 0, 100);
        lv_obj_add_event_cb(w->arc, media_vol, LV_EVENT_RELEASED, w);
        w->lname = label(page, g_fonts.text16, g_theme.text_dim);
        lv_obj_set_width(w->lname, S(260));
        lv_label_set_long_mode(w->lname, LV_LABEL_LONG_DOT);
        lv_obj_align(w->lname, LV_ALIGN_CENTER, 0, S(-110));
        w->big = label(page, g_fonts.text26, g_theme.text);
        lv_obj_set_width(w->big, S(300));
        lv_label_set_long_mode(w->big, LV_LABEL_LONG_SCROLL_CIRCULAR);
        lv_obj_align(w->big, LV_ALIGN_CENTER, 0, S(-60));
        w->sub = label(page, g_fonts.text16, g_theme.text_dim);
        lv_obj_set_width(w->sub, S(280));
        lv_label_set_long_mode(w->sub, LV_LABEL_LONG_DOT);
        lv_obj_align(w->sub, LV_ALIGN_CENTER, 0, S(-24));
        static const char *svc[3] = {"media_previous_track", "media_play_pause", "media_next_track"};
        static const uint32_t icons[3] = {ICON_SKIP_PREVIOUS, ICON_PLAY, ICON_SKIP_NEXT};
        for (int i = 0; i < 3; i++) {
            lv_obj_t *b = lv_button_create(page);
            int sz = i == 1 ? S(96) : S(72);
            lv_obj_set_size(b, sz, sz);
            lv_obj_set_style_radius(b, LV_RADIUS_CIRCLE, 0);
            lv_obj_set_style_bg_color(b, i == 1 ? g_theme.accent : lv_color_hex(0x26262c), 0);
            lv_obj_align(b, LV_ALIGN_CENTER, (i - 1) * S(104), S(56));
            lv_obj_set_user_data(b, (void *)svc[i]);
            lv_obj_t *l = label(b, g_fonts.icon34, i == 1 ? lv_color_hex(0x0a0a0c) : g_theme.text);
            lv_label_set_text(l, mdi(icons[i], ic));
            lv_obj_center(l);
            lv_obj_add_event_cb(b, media_btn, LV_EVENT_CLICKED, w);
            if (i == 1) w->btn_play = b;
        }
    } else {  // weather
        w->ic = label(page, g_fonts.icon56, g_theme.accent);
        lv_obj_align(w->ic, LV_ALIGN_CENTER, 0, S(-90));
        w->big = label(page, g_fonts.clock, g_theme.text);
        lv_obj_align(w->big, LV_ALIGN_CENTER, 0, S(-6));
        w->sub = label(page, g_fonts.text16, g_theme.text_dim);
        lv_obj_set_width(w->sub, S(320));
        lv_obj_align(w->sub, LV_ALIGN_CENTER, 0, S(52));
        w->lname = label(page, g_fonts.text20, g_theme.text);
        lv_obj_set_width(w->lname, S(280));
        lv_label_set_long_mode(w->lname, LV_LABEL_LONG_DOT);
        lv_obj_align(w->lname, LV_ALIGN_CENTER, 0, S(96));
    }
}

// --- lightpage: one dial for brightness / colour temperature / colour ---------------------

static void domain_of(const widget_t *w, char *out, size_t n)
{
    const char *dot = strchr(w->e, '.');
    size_t l = dot ? (size_t)(dot - w->e) : 0;
    if (l >= n) l = n - 1;
    memcpy(out, w->e, l);
    out[l] = 0;
}

// bit per LM_*: brightness, colour temperature, colour (from supported_color_modes)
static uint8_t light_modes(cJSON *s)
{
    cJSON *m = attr(s, "supported_color_modes"), *it;
    if (!cJSON_IsArray(m)) return 1 << LM_BRI;
    uint8_t r = 0;
    cJSON_ArrayForEach(it, m) {
        const char *v = cJSON_GetStringValue(it);
        if (!v || !strcmp(v, "onoff")) continue;
        r |= 1 << LM_BRI;
        if (!strcmp(v, "color_temp")) r |= 1 << LM_TEMP;
        else if (strcmp(v, "brightness") && strcmp(v, "white")) r |= 1 << LM_COLOR;   // hs, xy, rgb, rgbw, rgbww
    }
    return r;
}

static int num_attr(cJSON *s, const char *k, int def)
{
    cJSON *v = attr(s, k);
    return cJSON_IsNumber(v) ? (int)lround(v->valuedouble) : def;
}

static void kelvin_range(cJSON *s, int *lo, int *hi)
{
    *lo = num_attr(s, "min_color_temp_kelvin", 2000);
    *hi = num_attr(s, "max_color_temp_kelvin", 6500);
    if (*hi <= *lo) { *lo = 2000; *hi = 6500; }
}

// warm → white → cool, for t in 0..1
static lv_color_t kelvin_color(float t)
{
    lv_color_t warm = lv_color_hex(0xff9a3c), white = lv_color_hex(0xfff1dc), cool = lv_color_hex(0xbcd4ff);
    if (t < 0.5f) return lv_color_mix(white, warm, (uint8_t)(t * 2 * 255));
    return lv_color_mix(cool, white, (uint8_t)((t - 0.5f) * 2 * 255));
}

static lv_color_t light_rgb(cJSON *s, lv_color_t def)
{
    cJSON *rgb = attr(s, "rgb_color");
    if (cJSON_GetArraySize(rgb) != 3) return def;
    return lv_color_make(cJSON_GetArrayItem(rgb, 0)->valueint, cJSON_GetArrayItem(rgb, 1)->valueint,
                         cJSON_GetArrayItem(rgb, 2)->valueint);
}

static void light_value_text(widget_t *w, int v, bool on)
{
    char b[16];
    if (w->mode == LM_BRI) {
        if (on && v > 0) snprintf(b, sizeof(b), "%d%%", v);
        else strcpy(b, "Off");
    } else if (w->mode == LM_TEMP) {
        snprintf(b, sizeof(b), "%dK", v);
    } else {
        b[0] = 0;
        lv_obj_set_style_bg_color(w->swatch, lv_color_hsv_to_rgb(v % 360, 100, 100), 0);
    }
    lv_label_set_text(w->big, b);
}

// dial look + range for the current mode
static void light_mode_apply(widget_t *w, cJSON *s)
{
    static const char *names[3] = {"Brightness", "White", "Colour"};
    bool segs = w->mode != LM_BRI;
    if (segs) lv_obj_remove_flag(w->segs, LV_OBJ_FLAG_HIDDEN);
    else lv_obj_add_flag(w->segs, LV_OBJ_FLAG_HIDDEN);
    lv_obj_set_style_arc_opa(w->arc, segs ? LV_OPA_TRANSP : LV_OPA_COVER, LV_PART_MAIN);
    lv_obj_set_style_arc_opa(w->arc, segs ? LV_OPA_TRANSP : LV_OPA_COVER, LV_PART_INDICATOR);
    for (int i = 0; segs && i < N_SEG; i++) {
        lv_obj_t *seg = lv_obj_get_child(w->segs, i);
        float t = (i + 0.5f) / N_SEG;
        lv_color_t c = w->mode == LM_TEMP ? kelvin_color(t) : lv_color_hsv_to_rgb((uint16_t)(t * 360) % 360, 100, 100);
        lv_obj_set_style_arc_color(seg, c, LV_PART_MAIN);
    }
    if (w->mode == LM_BRI) lv_arc_set_range(w->arc, 0, 100);
    else if (w->mode == LM_COLOR) lv_arc_set_range(w->arc, 0, 359);
    else {
        int lo, hi;
        kelvin_range(s, &lo, &hi);
        lv_arc_set_range(w->arc, lo, hi);
    }
    if (w->mode == LM_COLOR) lv_obj_remove_flag(w->swatch, LV_OBJ_FLAG_HIDDEN);
    else lv_obj_add_flag(w->swatch, LV_OBJ_FLAG_HIDDEN);
    lv_label_set_text(w->sub, names[w->mode]);
    for (int i = 0; i < 3; i++) {
        bool act = i == w->mode;
        lv_obj_set_style_bg_color(w->chip[i], act ? g_theme.accent : lv_color_hex(0x26262c), 0);
        lv_obj_set_style_text_color(lv_obj_get_child(w->chip[i], 0), act ? lv_color_hex(0x0a0a0c) : g_theme.text, 0);
    }
}

static void light_refresh(widget_t *w, cJSON *s)
{
    const char *st = st_str(s);
    bool on = st && !strcmp(st, "on");
    bool avail = st && strcmp(st, "unavailable");
    uint8_t m = light_modes(s);
    if (m != w->modes) {   // place the chips for what this light can do
        w->modes = m;
        int n = 0, k = 0;
        for (int i = 0; i < 3; i++) n += (m >> i) & 1;
        for (int i = 0; i < 3; i++) {
            if (n > 1 && (m >> i) & 1) {
                lv_obj_remove_flag(w->chip[i], LV_OBJ_FLAG_HIDDEN);
                lv_obj_align(w->chip[i], LV_ALIGN_CENTER, (k++ * 2 - (n - 1)) * S(38), S(148));
            } else {
                lv_obj_add_flag(w->chip[i], LV_OBJ_FLAG_HIDDEN);
            }
        }
        if (!(m & (1 << w->mode))) w->mode = LM_BRI;
        if (m) lv_obj_remove_flag(w->arc, LV_OBJ_FLAG_HIDDEN);
        else lv_obj_add_flag(w->arc, LV_OBJ_FLAG_HIDDEN);   // on/off only: just the button
        light_mode_apply(w, s);
    }
    if (w->lname) lv_label_set_text(w->lname, display_name(w, s));
    lv_color_t c = light_rgb(s, g_theme.accent);
    lv_obj_set_style_bg_color(w->pwr, on ? c : lv_color_hex(0x26262c), 0);
    lv_obj_set_style_text_color(lv_obj_get_child(w->pwr, 0), on ? lv_color_hex(0x0a0a0c) : g_theme.text, 0);
    if (!avail) {
        lv_label_set_text(w->big, "—");
        lv_label_set_text(w->sub, "Unavailable");
        return;
    }
    if (!(w->modes & (1 << LM_BRI))) {
        lv_label_set_text(w->big, on ? "On" : "Off");
        lv_label_set_text(w->sub, "");
        return;
    }
    if (dragging(w)) return;
    if (w->mode == LM_TEMP) {   // the range can differ per light / after it came online
        int lo, hi;
        kelvin_range(s, &lo, &hi);
        lv_arc_set_range(w->arc, lo, hi);
    }
    int v;
    if (w->mode == LM_BRI) {
        v = on ? (int)lround(num_attr(s, "brightness", 0) * 100.0 / 255) : 0;
    } else if (w->mode == LM_TEMP) {
        int lo, hi;
        kelvin_range(s, &lo, &hi);
        v = num_attr(s, "color_temp_kelvin", (lo + hi) / 2);
    } else {
        cJSON *hs = attr(s, "hs_color");
        v = cJSON_GetArraySize(hs) == 2 && cJSON_IsNumber(cJSON_GetArrayItem(hs, 0))
                ? (int)lround(cJSON_GetArrayItem(hs, 0)->valuedouble) % 360 : 0;
    }
    lv_arc_set_value(w->arc, v);
    light_value_text(w, v, on);
}

static void light_changed(lv_event_t *e)
{
    widget_t *w = lv_event_get_user_data(e);
    light_value_text(w, lv_arc_get_value(w->arc), true);
    ui_activity();
}

static void light_release(lv_event_t *e)
{
    widget_t *w = lv_event_get_user_data(e);
    int v = lv_arc_get_value(w->arc);
    cJSON *d = cJSON_CreateObject();
    if (w->mode == LM_BRI && v <= 0) {
        cJSON_Delete(d);
        pal_call_service("light", "turn_off", w->e, NULL);
        return;
    }
    if (w->mode == LM_BRI) cJSON_AddNumberToObject(d, "brightness_pct", v);
    else if (w->mode == LM_TEMP) cJSON_AddNumberToObject(d, "color_temp_kelvin", v);
    else {
        cJSON *hs = cJSON_AddArrayToObject(d, "hs_color");
        cJSON_AddItemToArray(hs, cJSON_CreateNumber(v));
        cJSON_AddItemToArray(hs, cJSON_CreateNumber(100));
    }
    pal_call_service("light", "turn_on", w->e, d);
}

static void light_power(lv_event_t *e)
{
    widget_t *w = lv_event_get_user_data(e);
    ui_activity();
    char dom[24];
    domain_of(w, dom, sizeof(dom));
    pal_call_service(dom, "toggle", w->e, NULL);
    cJSON *s = state_of(w->e);
    cJSON *st = s ? cJSON_GetObjectItem(s, "state") : NULL;
    if (cJSON_IsString(st)) {   // optimistic until HA reports back
        cJSON_SetValuestring(st, !strcmp(st->valuestring, "on") ? "off" : "on");
        light_refresh(w, s);
    }
}

static void light_chip(lv_event_t *e)
{
    widget_t *w = lv_event_get_user_data(e);
    int m = (int)(intptr_t)lv_obj_get_user_data(lv_event_get_target(e));
    ui_activity();
    if (m == w->mode) return;
    w->mode = m;
    cJSON *s = state_of(w->e);
    light_mode_apply(w, s);
    light_refresh(w, s);
}

static lv_obj_t *circle_btn(lv_obj_t *page, uint32_t icon, int size, const lv_font_t *f)
{
    size = S(size);
    char ic[6];
    lv_obj_t *b = lv_button_create(page);
    lv_obj_set_size(b, size, size);
    lv_obj_set_style_radius(b, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_shadow_width(b, 0, 0);
    lv_obj_set_style_bg_color(b, lv_color_hex(0x26262c), 0);
    lv_obj_t *l = label(b, f, g_theme.text);
    lv_label_set_text(l, mdi(icon, ic));
    lv_obj_center(l);
    return b;
}

static void build_lightpage(lv_obj_t *page, widget_t *w)
{
    // the coloured track behind the dial (temperature / colour modes)
    w->segs = lv_obj_create(page);
    lv_obj_remove_style_all(w->segs);
    lv_obj_set_size(w->segs, S(430), S(430));
    lv_obj_center(w->segs);
    lv_obj_remove_flag(w->segs, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);
    for (int i = 0; i < N_SEG; i++) {
        lv_obj_t *a = lv_arc_create(w->segs);
        lv_obj_set_size(a, S(430), S(430));
        lv_obj_center(a);
        lv_arc_set_rotation(a, 135);
        lv_arc_set_bg_angles(a, i * 10, i * 10 + 11);   // 1° overlap: no hairline gaps
        lv_obj_remove_flag(a, LV_OBJ_FLAG_CLICKABLE);
        lv_obj_set_style_arc_width(a, S(18), LV_PART_MAIN);
        lv_obj_set_style_arc_rounded(a, i == 0 || i == N_SEG - 1, LV_PART_MAIN);
        lv_obj_set_style_arc_opa(a, LV_OPA_TRANSP, LV_PART_INDICATOR);
        lv_obj_set_style_bg_opa(a, LV_OPA_TRANSP, LV_PART_KNOB);
        lv_obj_set_style_pad_all(a, 0, LV_PART_KNOB);
    }
    lv_obj_add_flag(w->segs, LV_OBJ_FLAG_HIDDEN);
    w->arc = page_arc(page, 0, 100);
    lv_obj_add_event_cb(w->arc, light_changed, LV_EVENT_VALUE_CHANGED, w);
    lv_obj_add_event_cb(w->arc, light_release, LV_EVENT_RELEASED, w);
    w->pwr = circle_btn(page, w->icon, 84, g_fonts.icon34);
    lv_obj_align(w->pwr, LV_ALIGN_CENTER, 0, S(-100));
    lv_obj_add_event_cb(w->pwr, light_power, LV_EVENT_CLICKED, w);
    w->big = label(page, g_fonts.clock, g_theme.text);
    lv_obj_align(w->big, LV_ALIGN_CENTER, 0, S(-8));
    w->swatch = lv_obj_create(page);
    lv_obj_remove_style_all(w->swatch);
    lv_obj_set_size(w->swatch, S(76), S(76));
    lv_obj_align(w->swatch, LV_ALIGN_CENTER, 0, S(-8));
    lv_obj_set_style_radius(w->swatch, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_opa(w->swatch, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(w->swatch, S(3), 0);
    lv_obj_set_style_border_color(w->swatch, lv_color_white(), 0);
    lv_obj_add_flag(w->swatch, LV_OBJ_FLAG_HIDDEN);
    w->sub = label(page, g_fonts.text16, g_theme.text_dim);
    lv_obj_align(w->sub, LV_ALIGN_CENTER, 0, S(48));
    w->lname = label(page, g_fonts.text20, g_theme.text);
    lv_obj_set_width(w->lname, S(280));
    lv_label_set_long_mode(w->lname, LV_LABEL_LONG_DOT);
    lv_obj_align(w->lname, LV_ALIGN_CENTER, 0, S(82));
    static const uint32_t icons[3] = {ICON_BRIGHTNESS_6, ICON_WHITE_BALANCE_SUNNY, ICON_PALETTE};
    for (int i = 0; i < 3; i++) {
        w->chip[i] = circle_btn(page, icons[i], 60, g_fonts.icon22);
        lv_obj_set_user_data(w->chip[i], (void *)(intptr_t)i);
        lv_obj_add_event_cb(w->chip[i], light_chip, LV_EVENT_CLICKED, w);
        lv_obj_add_flag(w->chip[i], LV_OBJ_FLAG_HIDDEN);
    }
    w->mode = LM_BRI;
    w->modes = 0xff;   // force the first layout in light_refresh
}

// --- coverpage: position dial + open / stop / close ----------------------------------------

static void cover_refresh(widget_t *w, cJSON *s)
{
    char buf[32];
    if (w->lname) lv_label_set_text(w->lname, display_name(w, s));
    cJSON *pos = attr(s, "current_position");
    if (cJSON_IsNumber(pos)) {
        lv_obj_remove_flag(w->arc, LV_OBJ_FLAG_HIDDEN);
        if (!dragging(w)) {
            lv_arc_set_value(w->arc, pos->valueint);
            snprintf(buf, sizeof(buf), "%d%%", pos->valueint);
            lv_label_set_text(w->big, buf);
        }
    } else {
        lv_obj_add_flag(w->arc, LV_OBJ_FLAG_HIDDEN);
        state_text(w, s, buf, sizeof(buf));
        lv_label_set_text(w->big, buf);
    }
    state_text(w, s, buf, sizeof(buf));
    lv_label_set_text(w->sub, cJSON_IsNumber(pos) ? buf : "");
}

static void cover_changed(lv_event_t *e)
{
    widget_t *w = lv_event_get_user_data(e);
    lv_label_set_text_fmt(w->big, "%d%%", (int)lv_arc_get_value(w->arc));
    ui_activity();
}

static void cover_release(lv_event_t *e)
{
    widget_t *w = lv_event_get_user_data(e);
    cJSON *d = cJSON_CreateObject();
    cJSON_AddNumberToObject(d, "position", lv_arc_get_value(w->arc));
    pal_call_service("cover", "set_cover_position", w->e, d);
}

static void cover_btn(lv_event_t *e)
{
    widget_t *w = lv_event_get_user_data(e);
    ui_activity();
    pal_call_service("cover", lv_obj_get_user_data(lv_event_get_target(e)), w->e, NULL);
}

static void build_coverpage(lv_obj_t *page, widget_t *w)
{
    w->arc = page_arc(page, 0, 100);
    lv_obj_add_event_cb(w->arc, cover_changed, LV_EVENT_VALUE_CHANGED, w);
    lv_obj_add_event_cb(w->arc, cover_release, LV_EVENT_RELEASED, w);
    w->ic = label(page, g_fonts.icon34, g_theme.accent);
    char ic[6];
    lv_label_set_text(w->ic, mdi(w->icon, ic));
    lv_obj_align(w->ic, LV_ALIGN_CENTER, 0, S(-120));
    w->big = label(page, g_fonts.clock, g_theme.text);
    lv_obj_align(w->big, LV_ALIGN_CENTER, 0, S(-50));
    w->lname = label(page, g_fonts.text20, g_theme.text);
    lv_obj_set_width(w->lname, S(280));
    lv_label_set_long_mode(w->lname, LV_LABEL_LONG_DOT);
    lv_obj_align(w->lname, LV_ALIGN_CENTER, 0, S(4));
    static const char *svc[3] = {"open_cover", "stop_cover", "close_cover"};
    static const uint32_t icons[3] = {ICON_CHEVRON_UP, ICON_STOP, ICON_CHEVRON_DOWN};
    for (int i = 0; i < 3; i++) {
        lv_obj_t *b = circle_btn(page, icons[i], 72, g_fonts.icon34);
        lv_obj_align(b, LV_ALIGN_CENTER, (i - 1) * S(96), S(76));
        lv_obj_set_user_data(b, (void *)svc[i]);
        lv_obj_add_event_cb(b, cover_btn, LV_EVENT_CLICKED, w);
    }
    w->sub = label(page, g_fonts.text16, g_theme.text_dim);
    lv_obj_align(w->sub, LV_ALIGN_CENTER, 0, S(140));
}

// --- climate mode pill ------------------------------------------------------------------------

static void climate_mode(lv_event_t *e)
{
    widget_t *w = lv_event_get_user_data(e);
    ui_activity();
    cJSON *s = state_of(w->e);
    cJSON *modes = attr(s, "hvac_modes");
    const char *cur = st_str(s);
    int n = cJSON_GetArraySize(modes);
    if (n < 2 || !cur) return;
    int at = -1;
    for (int i = 0; i < n; i++)
        if (!strcmp(cJSON_GetStringValue(cJSON_GetArrayItem(modes, i)) ?: "", cur)) at = i;
    const char *next = cJSON_GetStringValue(cJSON_GetArrayItem(modes, (at + 1) % n));
    if (!next) return;
    cJSON *d = cJSON_CreateObject();
    cJSON_AddStringToObject(d, "hvac_mode", next);
    pal_call_service("climate", "set_hvac_mode", w->e, d);
    cJSON *st = cJSON_GetObjectItem(s, "state");
    if (cJSON_IsString(st)) {   // optimistic
        cJSON_SetValuestring(st, next);
        refresh(w);
    }
}

void ha_build_pages(cJSON *pages)
{
    ui_clear_pages();
    s_dial = NULL;
    s_n = 0;
    s_pages = 0;
    cJSON *p;
    cJSON_ArrayForEach(p, pages) {
        cJSON *ws = cJSON_GetObjectItem(p, "widgets");
        int cnt = cJSON_GetArraySize(ws);
        if (!cnt || s_n + cnt > MAX_W) continue;
        lv_obj_t *page = ui_add_page();
        s_pages++;
        const char *k0 = cJSON_GetStringValue(cJSON_GetObjectItem(cJSON_GetArrayItem(ws, 0), "k"));
        if (!(cnt == 1 && k0 && big_kind(k0))) {   // whole-page controls show their own name
            lv_obj_t *t = label(page, g_fonts.text16, g_theme.text_dim);
            lv_label_set_text(t, cJSON_GetStringValue(cJSON_GetObjectItem(p, "title")) ?: "");
            lv_obj_align(t, LV_ALIGN_TOP_MID, 0, S(26));
        }
        int idx = 0;
        cJSON *wj;
        cJSON_ArrayForEach(wj, ws) {
            widget_t *w = &s_w[s_n++];
            memset(w, 0, sizeof(*w));
            strlcpy(w->e, cJSON_GetStringValue(cJSON_GetObjectItem(wj, "e")) ?: "", sizeof(w->e));
            strlcpy(w->kind, cJSON_GetStringValue(cJSON_GetObjectItem(wj, "k")) ?: "sensor", sizeof(w->kind));
            strlcpy(w->name, cJSON_GetStringValue(cJSON_GetObjectItem(wj, "n")) ?: "", sizeof(w->name));
            cJSON *i = cJSON_GetObjectItem(wj, "i");
            w->icon = cJSON_IsNumber(i) ? (uint32_t)i->valuedouble : ICON_CIRCLE_OUTLINE;
            if (!strcmp(w->kind, "lightpage")) {
                build_lightpage(page, w);
            } else if (!strcmp(w->kind, "coverpage")) {
                build_coverpage(page, w);
            } else if (big_kind(w->kind)) {
                build_big(page, w);
            } else {
                // 1 → one big tile; 2 → side by side; 3 → 2 + 1; 4 → 2×2
                static const int pos[4][4][2] = {
                    {{233, 240}},
                    {{148, 240}, {318, 240}},
                    {{150, 160}, {316, 160}, {233, 326}},
                    {{150, 152}, {316, 152}, {150, 318}, {316, 318}},
                };
                int n = cnt > 4 ? 4 : cnt;
                int sz = n == 1 ? S(220) : S(156);
                build_tile(page, w, S(pos[n - 1][idx][0]), S(pos[n - 1][idx][1]), sz);
            }
            idx++;
            refresh(w);
        }
    }
    ESP_LOGI(TAG, "%d pages, %d widgets", s_pages, s_n);
    ha_resend_retain();
}

int ha_page_count(void) { return s_pages; }
lv_obj_t *ha_dial_obj(void) { return s_dial; }

void ha_resend_retain(void)
{
    const char *ids[MAX_W];
    for (int i = 0; i < s_n; i++) ids[i] = s_w[i].e;
    ws_send_retain(ids, s_n);
}

void ha_on_states(cJSON *states, bool full)
{
    if (!cJSON_IsObject(states)) return;
    if (full || !s_states) {
        cJSON_Delete(s_states);
        s_states = cJSON_CreateObject();
    }
    cJSON *it = states->child;
    while (it) {
        cJSON *next = it->next;
        char e[80];
        strlcpy(e, it->string ? it->string : "", sizeof(e));
        cJSON_DeleteItemFromObject(s_states, e);
        if (cJSON_IsObject(it)) {
            cJSON_DetachItemViaPointer(states, it);
            cJSON_AddItemToObject(s_states, e, it);
        }
        widget_t *w = find(e);
        if (w && !full) refresh(w);
        it = next;
    }
    if (full) refresh_all();
}

// Console "ui ctl <n>": the three device-control pages with made-up states, so
// their layout can be screenshotted without Home Assistant. n = light dial mode.
void ha_debug_controls(int light_mode)
{
    static const char *pages =
        "[{\"title\":\"Desk\",\"widgets\":[{\"e\":\"light.dbg\",\"k\":\"lightpage\",\"i\":983861,\"n\":\"Desk lamp\"}]},"
        "{\"title\":\"Hall\",\"widgets\":[{\"e\":\"climate.dbg\",\"k\":\"climate\",\"i\":983955}]},"
        "{\"title\":\"Blind\",\"widgets\":[{\"e\":\"cover.dbg\",\"k\":\"coverpage\",\"i\":983212}]}]";
    static const char *states =
        "{\"light.dbg\":{\"state\":\"on\",\"attributes\":{\"friendly_name\":\"Desk lamp\",\"brightness\":180,"
        "\"supported_color_modes\":[\"color_temp\",\"hs\"],\"color_temp_kelvin\":3200,\"min_color_temp_kelvin\":2200,"
        "\"max_color_temp_kelvin\":6500,\"hs_color\":[200,80],\"rgb_color\":[255,190,120]}},"
        "\"climate.dbg\":{\"state\":\"heat\",\"attributes\":{\"friendly_name\":\"Hall\",\"temperature\":21.5,"
        "\"current_temperature\":20.1,\"min_temp\":7,\"max_temp\":30,\"hvac_modes\":[\"off\",\"heat\",\"auto\"]}},"
        "\"cover.dbg\":{\"state\":\"open\",\"attributes\":{\"friendly_name\":\"Living room blind\",\"current_position\":65}}}";
    cJSON *p = cJSON_Parse(pages), *st = cJSON_Parse(states);
    ha_build_pages(p);
    ha_on_states(st, true);
    widget_t *w = find("light.dbg");
    if (w && light_mode >= 0 && light_mode < 3) {
        w->mode = light_mode;
        light_mode_apply(w, state_of(w->e));
        refresh(w);
    }
    cJSON_Delete(p);
    cJSON_Delete(st);
}
