package sh.martinez.pal.companion;

import android.app.PendingIntent;
import android.appwidget.AppWidgetManager;
import android.appwidget.AppWidgetProvider;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.os.Bundle;
import android.view.View;
import android.widget.RemoteViews;

import org.json.JSONArray;
import org.json.JSONObject;

/**
 * Home-screen widget: what's still open on the bucket list, in the organizer's
 * order, with a refresh button. Three rows by default, five when the widget is
 * tall enough. Tapping it opens the app on its bucket list.
 *
 * Data: GET /api/bucket with the paired token (so a person's phone also sees
 * their private items), home first and the gateway when away — the same as the
 * notes widget. Cached as {open, items:[{title, meta}]} so it draws instantly
 * and still shows something offline. Refreshes every 30 min, on the button, and
 * whenever the app opens or goes away.
 */
public class BucketWidgetProvider extends AppWidgetProvider {
    static final String ACTION_REFRESH = "sh.martinez.pal.companion.BUCKET_WIDGET_REFRESH";
    private static final String KIND = "bucket";
    private static final int MAX_ROWS = 5;
    private static final int[] ROW = {R.id.bucket_row_0, R.id.bucket_row_1, R.id.bucket_row_2, R.id.bucket_row_3, R.id.bucket_row_4};
    private static final int[] TEXT = {R.id.bucket_text_0, R.id.bucket_text_1, R.id.bucket_text_2, R.id.bucket_text_3, R.id.bucket_text_4};
    private static final int[] META = {R.id.bucket_meta_0, R.id.bucket_meta_1, R.id.bucket_meta_2, R.id.bucket_meta_3, R.id.bucket_meta_4};

    private static volatile boolean sRefreshing;

    /** Refresh every placed widget (from the app). No-op when none are placed. */
    static void refreshAll(Context ctx) {
        Context app = ctx.getApplicationContext();
        if (ids(app).length == 0) return;
        app.sendBroadcast(new Intent(app, BucketWidgetProvider.class).setAction(ACTION_REFRESH));
    }

    private static int[] ids(Context c) {
        return AppWidgetManager.getInstance(c).getAppWidgetIds(new ComponentName(c, BucketWidgetProvider.class));
    }

    @Override
    public void onUpdate(Context ctx, AppWidgetManager mgr, int[] appWidgetIds) {
        renderAll(ctx);
        fetchAsync(ctx);
    }

    @Override
    public void onAppWidgetOptionsChanged(Context ctx, AppWidgetManager mgr, int id, Bundle opts) {
        render(ctx, mgr, id);
    }

    @Override
    public void onReceive(Context ctx, Intent intent) {
        if (ACTION_REFRESH.equals(intent.getAction())) {
            fetchAsync(ctx);
            return;
        }
        super.onReceive(ctx, intent);
    }

    // --- fetch -----------------------------------------------------------------------------

    private void fetchAsync(Context ctx) {
        if (sRefreshing) return;
        sRefreshing = true;
        renderAll(ctx);
        final PendingResult pending = goAsync();
        final Context app = ctx.getApplicationContext();
        new Thread(() -> {
            try {
                fetch(app);
            } finally {
                sRefreshing = false;
                renderAll(app);
                pending.finish();
            }
        }, "pal-bucket-widget").start();
    }

    private static void fetch(Context c) {
        PalWidgetStore.Fetched f = PalWidgetStore.get(c, "/api/bucket");
        if (f.body == null) { PalWidgetStore.saveError(c, KIND, f.error); return; }
        try {
            PalWidgetStore.saveCache(c, KIND, digest(new JSONObject(f.body)).toString());
        } catch (Exception e) {
            PalWidgetStore.saveError(c, KIND, "offline");
        }
    }

    /** The open items (already in the organizer's order) as {open, items:[{title, meta}]}. */
    static JSONObject digest(JSONObject snap) throws Exception {
        JSONArray items = snap.optJSONArray("items");
        JSONArray out = new JSONArray();
        int open = 0;
        if (items != null) for (int i = 0; i < items.length(); i++) {
            JSONObject it = items.getJSONObject(i);
            if (!"open".equals(it.optString("status"))) continue;
            open++;
            if (out.length() >= MAX_ROWS) continue;
            String title = it.optString("title", "").trim();
            if (title.isEmpty()) title = it.optString("text", "").trim();
            StringBuilder meta = new StringBuilder();
            String cat = it.optString("category", "").trim();
            meta.append(cat.isEmpty() ? "New" : cat);
            int pr = it.optInt("priority", 0);
            if (pr == 1) meta.append(" · Soon");
            else if (pr == 3) meta.append(" · Someday");
            if (it.optBoolean("private", false)) meta.append(" · Only you");
            JSONArray att = it.optJSONArray("attachments");
            if (att != null && att.length() > 0) {
                int photos = 0, videos = 0, links = 0;
                for (int k = 0; k < att.length(); k++) {
                    String kind = att.getJSONObject(k).optString("kind");
                    if ("video".equals(kind)) videos++;
                    else if ("image".equals(kind)) photos++;
                    else links++;
                }
                if (links > 0) meta.append(" · Link");
                if (photos > 0) meta.append(photos == 1 ? " · Photo" : " · " + photos + " photos");
                if (videos > 0) meta.append(videos == 1 ? " · Video" : " · " + videos + " videos");
            }
            out.put(new JSONObject().put("title", title.isEmpty() ? "(untitled)" : title)
                .put("meta", meta.toString()));
        }
        return new JSONObject().put("open", open).put("items", out);
    }

    // --- render ----------------------------------------------------------------------------

    private static void renderAll(Context c) {
        AppWidgetManager mgr = AppWidgetManager.getInstance(c);
        for (int id : ids(c)) render(c, mgr, id);
    }

    private static int rowsFor(AppWidgetManager mgr, int id) {
        Bundle o = mgr.getAppWidgetOptions(id);
        int h = o == null ? 0 : o.getInt(AppWidgetManager.OPTION_APPWIDGET_MAX_HEIGHT, 0);
        return h >= 430 ? 5 : 3;
    }

    private static void render(Context c, AppWidgetManager mgr, int id) {
        RemoteViews v = new RemoteViews(c.getPackageName(), R.layout.widget_bucket);
        int flags = PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE;

        Intent refresh = new Intent(c, BucketWidgetProvider.class).setAction(ACTION_REFRESH);
        v.setOnClickPendingIntent(R.id.bucket_refresh, PendingIntent.getBroadcast(c, 0, refresh, flags));
        v.setViewVisibility(R.id.bucket_refresh, sRefreshing ? View.GONE : View.VISIBLE);
        v.setViewVisibility(R.id.bucket_progress, sRefreshing ? View.VISIBLE : View.GONE);

        Intent open = new Intent(c, MainActivity.class)
            .putExtra(NotesWidgetProvider.EXTRA_OPEN, "bucket")
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_SINGLE_TOP);
        PendingIntent openPi = PendingIntent.getActivity(c, 2, open, flags);
        v.setOnClickPendingIntent(R.id.bucket_header, openPi);
        v.setOnClickPendingIntent(R.id.bucket_empty, openPi);

        JSONObject data = null;
        try {
            String raw = PalWidgetStore.cached(c, KIND);
            if (!raw.isEmpty()) data = new JSONObject(raw);
        } catch (Exception ignored) { }
        JSONArray items = data == null ? null : data.optJSONArray("items");
        String err = PalWidgetStore.lastError(c, KIND);
        int max = rowsFor(mgr, id);
        int shown = 0;
        for (int i = 0; i < MAX_ROWS; i++) {
            JSONObject it = (items != null && i < items.length() && i < max) ? items.optJSONObject(i) : null;
            if (it == null) { v.setViewVisibility(ROW[i], View.GONE); continue; }
            v.setTextViewText(TEXT[i], it.optString("title"));
            v.setTextViewText(META[i], it.optString("meta"));
            v.setViewVisibility(ROW[i], View.VISIBLE);
            v.setOnClickPendingIntent(ROW[i], openPi);
            shown++;
        }

        String status = statusLine(c, err, data);
        v.setTextViewText(R.id.bucket_status, status);
        v.setViewVisibility(R.id.bucket_status, status.isEmpty() ? View.GONE : View.VISIBLE);
        if (shown == 0) {
            v.setTextViewText(R.id.bucket_empty, emptyText(err, data != null));
            v.setViewVisibility(R.id.bucket_empty, View.VISIBLE);
        } else {
            v.setViewVisibility(R.id.bucket_empty, View.GONE);
        }
        mgr.updateAppWidget(id, v);
    }

    private static String emptyText(String err, boolean haveData) {
        if ("setup".equals(err)) return "Open PAL once to connect this widget";
        if ("auth".equals(err)) return "This phone isn't paired with PAL any more";
        if (!haveData && "offline".equals(err)) return "Can't reach PAL right now";
        if (!haveData) return "Loading…";
        return "Nothing on the bucket list yet.\nShare a link or photo to PAL, or just tell PAL.";
    }

    private static String statusLine(Context c, String err, JSONObject data) {
        if (data == null) return "";
        if ("offline".equals(err)) return "Offline";
        if ("auth".equals(err)) return "Not paired";
        int open = data.optInt("open", 0);
        return open > 0 ? open + " open" : "";
    }
}
