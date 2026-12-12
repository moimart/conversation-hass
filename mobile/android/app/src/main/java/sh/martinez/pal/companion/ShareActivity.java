package sh.martinez.pal.companion;

import android.app.Activity;
import android.content.ContentResolver;
import android.content.Intent;
import android.database.Cursor;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.media.MediaMetadataRetriever;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.provider.OpenableColumns;
import android.text.TextUtils;
import android.util.Size;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Share sheet: "PAL · Bucket list" in any app's share menu. Adds the shared
 * link, text, photos or videos to the household bucket list without booting
 * the WebView app.
 *
 * Flow: POST {base}/api/bucket {text, url, media} → the item; then each file is
 * streamed to POST {base}/api/bucket/{id}/media (raw body + Content-Type).
 * Base and token come from PalWidgetStore (the app hands them over on every
 * launch; the token is Keystore-encrypted there). Home first (2 s /health
 * probe, the same order the app and the notes widget use), then the gateway.
 */
public class ShareActivity extends Activity {

    private static final int MAX_FILES = 10;
    private static final int MAX_TEXT = 300;
    private static final Pattern URL_RE = Pattern.compile("https?://[^\\s<>\"']+", Pattern.CASE_INSENSITIVE);

    /** One shared file. */
    private static final class Media {
        final Uri uri;
        final String mime;
        String name = "";
        long size = -1;
        Media(Uri uri, String mime) { this.uri = uri; this.mime = mime; }
        boolean video() { return mime.startsWith("video/"); }
    }

    private final List<Media> media = new ArrayList<>();
    private final ExecutorService io = Executors.newSingleThreadExecutor();
    private final Handler ui = new Handler(Looper.getMainLooper());

    private String link = "";          // the shared URL, if any
    private String sharedText = "";    // shared text without the URL
    private boolean paired;

    // upload state (survives a retry so a failed upload doesn't create a second item)
    private String createdId = null;
    private int uploadedCount = 0;
    private volatile boolean busy = false;
    private volatile boolean cancelled = false;
    private volatile HttpURLConnection current;

    private EditText note;
    private Button addBtn, cancelBtn;
    private LinearLayout progressBox;
    private TextView progressLabel, errorView;
    private ProgressBar progress;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_share);

        note = findViewById(R.id.share_note);
        addBtn = findViewById(R.id.share_add);
        cancelBtn = findViewById(R.id.share_cancel);
        progressBox = findViewById(R.id.share_progress_box);
        progressLabel = findViewById(R.id.share_progress_label);
        progress = findViewById(R.id.share_progress);
        errorView = findViewById(R.id.share_error);

        findViewById(R.id.share_scrim).setOnClickListener(v -> { if (!busy) finish(); });
        cancelBtn.setOnClickListener(v -> cancel());

        PalWidgetStore store = PalWidgetStore.load(this);
        paired = store.configured() && !store.token.isEmpty();
        if (!paired) {
            showNotPaired();
            return;
        }
        readIntent(getIntent());
        if (media.isEmpty() && link.isEmpty() && sharedText.isEmpty()) {
            showError(getString(R.string.share_nothing));
            addBtn.setEnabled(false);
            note.setVisibility(View.GONE);
            return;
        }
        render();
        addBtn.setOnClickListener(v -> start());
    }

    @Override
    public void onBackPressed() { cancel(); }

    @Override
    protected void onDestroy() {
        cancelled = true;
        HttpURLConnection c = current;
        if (c != null) new Thread(c::disconnect).start();
        io.shutdownNow();
        super.onDestroy();
    }

    private void cancel() {
        cancelled = true;
        HttpURLConnection c = current;
        if (c != null) new Thread(c::disconnect).start();
        finish();
    }

    // ---- what was shared ------------------------------------------------------------------

    @SuppressWarnings("deprecation")
    private void readIntent(Intent in) {
        if (in == null) return;
        String action = in.getAction();
        String type = in.getType() == null ? "" : in.getType();
        ContentResolver cr = getContentResolver();

        List<Uri> uris = new ArrayList<>();
        if (Intent.ACTION_SEND_MULTIPLE.equals(action)) {
            ArrayList<Uri> list = in.getParcelableArrayListExtra(Intent.EXTRA_STREAM);
            if (list != null) uris.addAll(list);
        } else if (Intent.ACTION_SEND.equals(action)) {
            Uri u = in.getParcelableExtra(Intent.EXTRA_STREAM);
            if (u != null) uris.add(u);
        }
        for (Uri u : uris) {
            if (media.size() >= MAX_FILES) break;
            String mime = null;
            try { mime = cr.getType(u); } catch (Exception ignored) { }
            if (mime == null || mime.endsWith("/*")) mime = guessMime(u, type);
            if (mime == null || !(mime.startsWith("image/") || mime.startsWith("video/"))) continue;
            Media m = new Media(u, mime);
            describe(cr, m);
            media.add(m);
        }

        CharSequence textSeq = in.getCharSequenceExtra(Intent.EXTRA_TEXT);
        String text = textSeq == null ? "" : textSeq.toString().trim();
        String subject = in.getStringExtra(Intent.EXTRA_SUBJECT);
        subject = subject == null ? "" : subject.trim();

        Matcher m = URL_RE.matcher(text);
        if (m.find()) {
            link = trimUrl(m.group());
            sharedText = (text.substring(0, m.start()) + " " + text.substring(m.end())).trim()
                .replaceAll("\\s+", " ");
        } else {
            sharedText = text;
        }
        // Note prefill: the subject (page title) or the words around the link.
        String prefill = !subject.isEmpty() ? subject : sharedText;
        if (!link.isEmpty() || !media.isEmpty()) {
            note.setText(clip(prefill));
        } else {
            // plain text: the text itself is the wish — editable in the note field
            note.setText(clip(!sharedText.isEmpty() ? sharedText : subject));
        }
        note.setSelection(note.getText().length());
    }

    private static String guessMime(Uri u, String intentType) {
        String path = u.getLastPathSegment() == null ? "" : u.getLastPathSegment().toLowerCase(Locale.ROOT);
        if (path.matches(".*\\.(jpe?g|png|webp|gif|heic|heif)$")) return "image/" +
            (path.endsWith("png") ? "png" : path.endsWith("webp") ? "webp" : path.endsWith("gif") ? "gif"
                : path.matches(".*\\.hei[cf]$") ? "heic" : "jpeg");
        if (path.matches(".*\\.(mp4|mov|m4v|webm|3gp|mkv)$")) return path.endsWith("webm") ? "video/webm"
            : path.endsWith("mov") ? "video/quicktime" : "video/mp4";
        if (intentType.startsWith("image/")) return intentType.equals("image/*") ? "image/jpeg" : intentType;
        if (intentType.startsWith("video/")) return intentType.equals("video/*") ? "video/mp4" : intentType;
        return null;
    }

    private static void describe(ContentResolver cr, Media m) {
        try (Cursor c = cr.query(m.uri, new String[]{OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE},
                null, null, null)) {
            if (c != null && c.moveToFirst()) {
                int n = c.getColumnIndex(OpenableColumns.DISPLAY_NAME);
                int s = c.getColumnIndex(OpenableColumns.SIZE);
                if (n >= 0 && !c.isNull(n)) m.name = c.getString(n);
                if (s >= 0 && !c.isNull(s)) m.size = c.getLong(s);
            }
        } catch (Exception ignored) { }
    }

    private static String trimUrl(String u) {
        while (!u.isEmpty() && ".,;:!?)]}".indexOf(u.charAt(u.length() - 1)) >= 0) u = u.substring(0, u.length() - 1);
        return u;
    }

    private static String clip(String s) {
        s = s == null ? "" : s.trim();
        return s.length() > MAX_TEXT ? s.substring(0, MAX_TEXT) : s;
    }

    // ---- the sheet ----------------------------------------------------------------------------

    private void render() {
        TextView title = findViewById(R.id.share_title);
        int photos = 0, videos = 0;
        for (Media m : media) { if (m.video()) videos++; else photos++; }
        if (!media.isEmpty()) {
            title.setText(photos > 0 && videos > 0 ? "Add these to the bucket list"
                : videos > 0 ? (videos == 1 ? "Add this video" : "Add " + videos + " videos")
                : (photos == 1 ? "Add this photo" : "Add " + photos + " photos"));
            showThumbs();
        } else if (!link.isEmpty()) {
            title.setText("Add this link");
        }
        if (!link.isEmpty()) {
            findViewById(R.id.share_link_box).setVisibility(View.VISIBLE);
            ((TextView) findViewById(R.id.share_link_host)).setText(host(link));
            ((TextView) findViewById(R.id.share_link_url)).setText(link);
        }
        // long plain text that doesn't fit the note: show it in full above
        if (link.isEmpty() && media.isEmpty() && sharedText.length() > MAX_TEXT) {
            TextView t = findViewById(R.id.share_text);
            t.setVisibility(View.VISIBLE);
            t.setText(sharedText);
        }
    }

    private static String host(String url) {
        try {
            String h = Uri.parse(url).getHost();
            if (h == null) return url;
            return h.startsWith("www.") ? h.substring(4) : h;
        } catch (Exception e) { return url; }
    }

    private int dp(float v) {
        return (int) TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, v, getResources().getDisplayMetrics());
    }

    private void showThumbs() {
        findViewById(R.id.share_thumbs_scroll).setVisibility(View.VISIBLE);
        LinearLayout row = findViewById(R.id.share_thumbs);
        int side = dp(media.size() == 1 ? 120 : 84);
        for (Media m : media) {
            FrameLayout cell = new FrameLayout(this);
            LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(side, side);
            lp.rightMargin = dp(8);
            cell.setLayoutParams(lp);
            cell.setBackgroundResource(R.drawable.share_thumb_bg);
            cell.setClipToOutline(true);
            ImageView img = new ImageView(this);
            img.setScaleType(ImageView.ScaleType.CENTER_CROP);
            cell.addView(img, new FrameLayout.LayoutParams(side, side));
            if (m.video()) {
                ImageView play = new ImageView(this);
                play.setImageResource(R.drawable.share_ic_play);
                cell.addView(play, new FrameLayout.LayoutParams(dp(28), dp(28), Gravity.CENTER));
            }
            row.addView(cell);
            io.execute(() -> {
                Bitmap b = thumb(m, side);
                if (b != null) ui.post(() -> img.setImageBitmap(b));
            });
        }
    }

    private Bitmap thumb(Media m, int side) {
        ContentResolver cr = getContentResolver();
        try {
            if (Build.VERSION.SDK_INT >= 29) return cr.loadThumbnail(m.uri, new Size(side, side), null);
        } catch (Exception ignored) { }
        try {
            if (m.video()) {
                MediaMetadataRetriever r = new MediaMetadataRetriever();
                try {
                    r.setDataSource(this, m.uri);
                    Bitmap f = r.getFrameAtTime(1_000_000, MediaMetadataRetriever.OPTION_CLOSEST_SYNC);
                    return f == null ? null : Bitmap.createScaledBitmap(f, side, side * f.getHeight() / Math.max(1, f.getWidth()), true);
                } finally {
                    try { r.release(); } catch (Exception ignored) { }
                }
            }
            BitmapFactory.Options o = new BitmapFactory.Options();
            o.inJustDecodeBounds = true;
            try (InputStream in = cr.openInputStream(m.uri)) { BitmapFactory.decodeStream(in, null, o); }
            int sample = 1;
            while (o.outWidth / (sample * 2) >= side && o.outHeight / (sample * 2) >= side) sample *= 2;
            BitmapFactory.Options d = new BitmapFactory.Options();
            d.inSampleSize = sample;
            try (InputStream in = cr.openInputStream(m.uri)) { return BitmapFactory.decodeStream(in, null, d); }
        } catch (Exception e) {
            return null;
        }
    }

    private void showNotPaired() {
        ((TextView) findViewById(R.id.share_title)).setText(R.string.share_not_paired);
        note.setVisibility(View.GONE);
        addBtn.setText(R.string.share_open_pal);
        addBtn.setOnClickListener(v -> {
            Intent i = new Intent(this, MainActivity.class);
            i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            startActivity(i);
            finish();
        });
    }

    private void showError(String msg) {
        errorView.setText(msg);
        errorView.setVisibility(TextUtils.isEmpty(msg) ? View.GONE : View.VISIBLE);
    }

    private void setBusy(boolean b) {
        busy = b;
        addBtn.setEnabled(!b);
        note.setEnabled(!b);
        progressBox.setVisibility(b && !media.isEmpty() ? View.VISIBLE : View.GONE);
        if (b) addBtn.setText("Adding…");
    }

    // ---- sending --------------------------------------------------------------------------------

    private void start() {
        if (busy) return;
        showError("");
        setBusy(true);
        final String noteText = note.getText().toString().trim();
        io.execute(() -> {
            String err = send(noteText);
            ui.post(() -> {
                if (isFinishing() || isDestroyed()) return;
                if (err == null) {
                    Toast.makeText(getApplicationContext(), R.string.share_done, Toast.LENGTH_SHORT).show();
                    finish();
                } else if (!cancelled) {
                    setBusy(false);
                    addBtn.setText(createdId != null ? "Try again" : getString(R.string.share_add));
                    showError(err);
                }
            });
        });
    }

    /** Runs on the io thread. Returns null on success, or what to tell the user. */
    private String send(String noteText) {
        PalWidgetStore s = PalWidgetStore.load(this);
        if (s.token.isEmpty()) return getString(R.string.share_not_paired);
        String base = pickBase(s);
        if (base == null) return "Can't reach PAL right now. Check your connection and try again.";

        if (createdId == null) {
            try {
                JSONObject body = new JSONObject();
                String text = noteText;
                if (text.isEmpty() && link.isEmpty() && media.isEmpty()) text = clip(sharedText);
                body.put("text", text);
                if (!link.isEmpty()) body.put("url", link);
                body.put("media", media.size());
                Resp r = request("POST", base + "/api/bucket", s.token, "application/json",
                    body.toString().getBytes(StandardCharsets.UTF_8));
                if (r.code != 200 && r.code != 201) return errorText(r);
                createdId = new JSONObject(r.body).getString("id");
            } catch (Exception e) {
                return cancelled ? null : "Couldn't reach PAL (" + e.getClass().getSimpleName() + ").";
            }
        }
        for (int i = uploadedCount; i < media.size(); i++) {
            if (cancelled) return null;
            Media m = media.get(i);
            final int n = i + 1;
            ui.post(() -> {
                progressLabel.setText(media.size() == 1
                    ? (m.video() ? "Uploading the video…" : "Uploading the photo…")
                    : "Uploading " + n + " of " + media.size() + "…");
                progress.setProgress(0);
            });
            String err = upload(base, s.token, m);
            if (err != null) return err;
            uploadedCount = n;
        }
        return null;
    }

    /** Home when its /health answers within 2 s, else the gateway. */
    private static String pickBase(PalWidgetStore s) {
        if (!s.home.isEmpty()) {
            try {
                HttpURLConnection h = (HttpURLConnection) new URL(s.home + "/health").openConnection();
                h.setConnectTimeout(2000);
                h.setReadTimeout(2000);
                h.setUseCaches(false);
                int code = h.getResponseCode();
                h.disconnect();
                if (code == 200) return s.home;
            } catch (Exception ignored) { }
        }
        if (!s.gateway.isEmpty()) return s.gateway;
        return s.home.isEmpty() ? null : s.home;
    }

    private String upload(String base, String token, Media m) {
        HttpURLConnection h = null;
        try {
            h = (HttpURLConnection) new URL(base + "/api/bucket/" + Uri.encode(createdId) + "/media").openConnection();
            current = h;
            h.setRequestMethod("POST");
            h.setDoOutput(true);
            h.setConnectTimeout(10000);
            h.setReadTimeout(300000);
            h.setUseCaches(false);
            h.setRequestProperty("Authorization", "Bearer " + token);
            h.setRequestProperty("Content-Type", m.mime);
            String fname = m.name.replaceAll("[^A-Za-z0-9._ -]", "_");
            if (!fname.isEmpty()) h.setRequestProperty("X-Filename", fname.length() > 120 ? fname.substring(0, 120) : fname);
            if (m.size > 0) h.setFixedLengthStreamingMode(m.size);
            else h.setChunkedStreamingMode(64 * 1024);

            final long total = m.size;
            long sent = 0, lastUi = 0;
            byte[] buf = new byte[64 * 1024];
            try (InputStream in = getContentResolver().openInputStream(m.uri);
                 OutputStream out = h.getOutputStream()) {
                if (in == null) return "Couldn't open " + (m.video() ? "the video." : "the photo.");
                int r;
                while ((r = in.read(buf)) > 0) {
                    if (cancelled) return null;
                    out.write(buf, 0, r);
                    sent += r;
                    long now = System.currentTimeMillis();
                    if (now - lastUi > 120) {
                        lastUi = now;
                        final long done = sent;
                        ui.post(() -> showBytes(done, total));
                    }
                }
            }
            final long done = sent;
            ui.post(() -> showBytes(done, total));
            int code = h.getResponseCode();
            if (code >= 200 && code < 300) return null;
            Resp resp = new Resp(code, readAll(h.getErrorStream()));
            if (code == 413) return (m.video() ? "That video" : "That photo") + " is too big to send"
                + (errorBody(resp).isEmpty() ? "." : ": " + errorBody(resp));
            if (code == 415) return "PAL can only keep photos and videos.";
            return errorText(resp);
        } catch (Exception e) {
            return cancelled ? null : "The upload stopped (" + e.getClass().getSimpleName() + "). Try again.";
        } finally {
            current = null;
            if (h != null) h.disconnect();
        }
    }

    private void showBytes(long done, long total) {
        String label = progressLabel.getText().toString();
        int dot = label.indexOf('…');
        if (dot >= 0) label = label.substring(0, dot + 1);
        if (total > 0) {
            progress.setIndeterminate(false);
            progress.setProgress((int) (1000L * Math.min(done, total) / total));
            progressLabel.setText(label + "  " + mb(done) + " / " + mb(total));
        } else {
            progress.setIndeterminate(true);
            progressLabel.setText(label + "  " + mb(done));
        }
    }

    private static String mb(long b) {
        if (b < 1024 * 1024) return Math.max(1, b / 1024) + " KB";
        return String.format(Locale.ROOT, "%.1f MB", b / (1024.0 * 1024.0));
    }

    // ---- http helpers -----------------------------------------------------------------------

    private static final class Resp {
        final int code; final String body;
        Resp(int code, String body) { this.code = code; this.body = body == null ? "" : body; }
    }

    private Resp request(String method, String url, String token, String type, byte[] body) throws Exception {
        HttpURLConnection h = (HttpURLConnection) new URL(url).openConnection();
        current = h;
        try {
            h.setRequestMethod(method);
            h.setConnectTimeout(10000);
            h.setReadTimeout(30000);
            h.setUseCaches(false);
            h.setRequestProperty("Authorization", "Bearer " + token);
            if (body != null) {
                h.setDoOutput(true);
                h.setRequestProperty("Content-Type", type);
                h.setFixedLengthStreamingMode(body.length);
                try (OutputStream out = h.getOutputStream()) { out.write(body); }
            }
            int code = h.getResponseCode();
            String text = readAll(code < 400 ? h.getInputStream() : h.getErrorStream());
            return new Resp(code, text);
        } finally {
            current = null;
            h.disconnect();
        }
    }

    private static String readAll(InputStream in) {
        if (in == null) return "";
        try (InputStream i = in) {
            ByteArrayOutputStream bo = new ByteArrayOutputStream();
            byte[] b = new byte[8192];
            int r;
            while ((r = i.read(b)) > 0 && bo.size() < 64 * 1024) bo.write(b, 0, r);
            return bo.toString("UTF-8");
        } catch (Exception e) {
            return "";
        }
    }

    private static String errorBody(Resp r) {
        try { return new JSONObject(r.body).optString("error", ""); } catch (Exception e) { return ""; }
    }

    private static String errorText(Resp r) {
        String e = errorBody(r);
        if (!e.isEmpty()) return e;
        if (r.code == 401) return "PAL didn't recognise this phone. Open PAL and pair it again.";
        if (r.code == 403) return "This device isn't allowed to change the bucket list.";
        if (r.code == 404) return "This PAL doesn't have a bucket list yet. Update PAL and try again.";
        return "PAL couldn't add it (error " + r.code + ").";
    }
}
