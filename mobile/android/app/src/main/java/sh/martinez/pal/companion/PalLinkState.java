package sh.martinez.pal.companion;

import android.Manifest;
import android.content.Context;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.os.Build;

import androidx.core.content.ContextCompat;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.CopyOnWriteArrayList;

/**
 * Persisted PAL Round link settings (SharedPreferences) + live, process-local
 * link status shared between {@link PalLinkService} and {@link PalLinkPlugin}.
 * Several Rounds can be paired: each gets its own link in the service.
 */
final class PalLinkState {

    private PalLinkState() {}

    static final String PREFS = "pal_link";
    static final String KEY_ENABLED = "enabled";
    static final String KEY_DEVICES = "devices";      // JSON [{"a": address, "n": name}]
    static final String KEY_ADDRESS = "address";      // (single-Round builds; migrated)
    static final String KEY_NAME = "device_name";
    static final String KEY_HOST = "gateway_host";

    interface Listener { void onChange(); }

    /** A paired Round. */
    static final class Device {
        final String address;
        final String name;
        Device(String address, String name) { this.address = address; this.name = name; }
    }

    /** Live state of one Round's link. */
    static final class Live {
        final boolean connected, linkUp;
        final int streams;
        Live(boolean connected, boolean linkUp, int streams) {
            this.connected = connected; this.linkUp = linkUp; this.streams = streams;
        }
    }

    private static final Map<String, Live> live = new ConcurrentHashMap<>();
    private static final CopyOnWriteArrayList<Listener> listeners = new CopyOnWriteArrayList<>();

    static SharedPreferences prefs(Context ctx) {
        return ctx.getApplicationContext().getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    static boolean isEnabled(Context ctx) { return prefs(ctx).getBoolean(KEY_ENABLED, false); }
    static String gatewayHost(Context ctx) { return prefs(ctx).getString(KEY_HOST, null); }
    static boolean isPaired(Context ctx) { return !devices(ctx).isEmpty(); }

    /** The paired Rounds (a single-Round install's entry is migrated on first read). */
    static synchronized List<Device> devices(Context ctx) {
        SharedPreferences p = prefs(ctx);
        List<Device> out = new ArrayList<>();
        String raw = p.getString(KEY_DEVICES, null);
        if (raw == null) {
            String a = p.getString(KEY_ADDRESS, null);
            if (a != null) out.add(new Device(a, p.getString(KEY_NAME, null)));
            save(ctx, out);
            p.edit().remove(KEY_ADDRESS).remove(KEY_NAME).apply();
            return out;
        }
        try {
            JSONArray arr = new JSONArray(raw);
            for (int i = 0; i < arr.length(); i++) {
                JSONObject o = arr.getJSONObject(i);
                String a = o.optString("a", "");
                if (!a.isEmpty()) out.add(new Device(a, o.isNull("n") ? null : o.optString("n", null)));
            }
        } catch (Exception e) {
            android.util.Log.w(PalLinkService.TAG, "bad stored device list", e);
        }
        return out;
    }

    private static void save(Context ctx, List<Device> list) {
        JSONArray arr = new JSONArray();
        for (Device d : list) {
            try {
                JSONObject o = new JSONObject();
                o.put("a", d.address);
                if (d.name != null) o.put("n", d.name);
                arr.put(o);
            } catch (Exception ignored) { }
        }
        prefs(ctx).edit().putString(KEY_DEVICES, arr.toString()).apply();
    }

    /** Add a Round (or rename it, when that address is already paired). */
    static synchronized void addDevice(Context ctx, String address, String name) {
        List<Device> list = devices(ctx);
        for (int i = 0; i < list.size(); i++) {
            if (list.get(i).address.equalsIgnoreCase(address)) {
                list.set(i, new Device(list.get(i).address, name));
                save(ctx, list);
                return;
            }
        }
        list.add(new Device(address, name));
        save(ctx, list);
    }

    /** Forget one Round; true if it was paired. */
    static synchronized boolean removeDevice(Context ctx, String address) {
        List<Device> list = devices(ctx);
        boolean gone = list.removeIf(d -> d.address.equalsIgnoreCase(address));
        if (gone) save(ctx, list);
        return gone;
    }

    /** Runtime permission needed to talk GATT (Android 12+), always true before. */
    static boolean hasConnectPermission(Context ctx) {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.S) return true;
        return ContextCompat.checkSelfPermission(ctx, Manifest.permission.BLUETOOTH_CONNECT)
            == PackageManager.PERMISSION_GRANTED;
    }

    static boolean shouldRun(Context ctx) {
        String host = gatewayHost(ctx);
        return isEnabled(ctx) && isPaired(ctx) && host != null && !host.isEmpty()
            && hasConnectPermission(ctx);
    }

    /** Start the relay service if the user enabled it (app launch / boot). */
    static void startIfEnabled(Context ctx) {
        if (!shouldRun(ctx)) return;
        try {
            PalLinkService.start(ctx);
        } catch (Exception e) {
            // e.g. ForegroundServiceStartNotAllowedException from the background.
            android.util.Log.w(PalLinkService.TAG, "couldn't start link service", e);
        }
    }

    /** Live state of one Round (all false/0 when its link isn't running). */
    static Live liveOf(String address) {
        Live l = live.get(address);
        return l != null ? l : new Live(false, false, 0);
    }

    /** Any Round's link is up. */
    static boolean isLinkUp() {
        for (Live l : live.values()) if (l.linkUp) return true;
        return false;
    }

    /** Streams relayed right now, over every Round. */
    static int streamCount() {
        int n = 0;
        for (Live l : live.values()) n += l.streams;
        return n;
    }

    static void setLive(String address, boolean isConnected, boolean isLinkUp, int streamCount) {
        Live old = live.get(address);
        boolean changed = old == null || old.connected != isConnected || old.linkUp != isLinkUp
            || old.streams != streamCount;
        live.put(address, new Live(isConnected, isLinkUp, streamCount));
        if (changed) notifyChanged();
    }

    static void clearLive(String address) {
        if (live.remove(address) != null) notifyChanged();
    }

    static void notifyChanged() {
        for (Listener l : listeners) {
            try { l.onChange(); } catch (Exception ignored) { /* never let a listener kill the link */ }
        }
    }

    static void addListener(Listener l) { listeners.add(l); }
    static void removeListener(Listener l) { listeners.remove(l); }
}
