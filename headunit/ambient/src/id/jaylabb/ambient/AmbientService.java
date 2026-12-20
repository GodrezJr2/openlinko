package id.jaylabb.ambient;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.os.IBinder;
import android.os.SystemClock;

import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.security.KeyFactory;
import java.security.KeyPair;
import java.security.KeyPairGenerator;
import java.security.spec.PKCS8EncodedKeySpec;
import java.security.spec.X509EncodedKeySpec;
import java.text.SimpleDateFormat;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Date;
import java.util.LinkedList;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/**
 * Owns the one ADB link to the head unit's own adbd (127.0.0.1:5555) and a single car thread that runs
 * one-off jobs (tap a colour, brightness, probes, zone tests) first and effect chunks in between.
 */
public class AmbientService extends Service {
    static final String CHANNEL = "amb";
    static volatile AmbientService I;

    // status for the UI
    static volatile String link = "menghubungkan";
    static volatile int stOn = -1, stBri = -1, stColor = -1, stMusic = -1, stDrive = -1;
    static volatile String effectId = null;
    static final LinkedList<String> LOG = new LinkedList<>();

    interface Job { void run(Car car) throws Exception; }

    private final Object lock = new Object();
    private final ArrayDeque<Job> jobs = new ArrayDeque<>();
    private final Effects.Ctx ctx = new Effects.Ctx();
    private Effects.Effect effect;
    private volatile boolean quit;
    private Thread thread;
    volatile int transMs = 90;

    // ---- lifecycle -------------------------------------------------------------------------------------------

    @Override public void onCreate() {
        super.onCreate();
        I = this;
        SharedPreferences p = prefs(this);
        ctx.base = p.getInt("base", 19);
        ctx.bri = p.getInt("bri", 5);
        ctx.tempo = p.getFloat("tempo", 0.5f);
        transMs = p.getInt("trans", 90);
        NotificationManager nm = getSystemService(NotificationManager.class);
        nm.createNotificationChannel(new NotificationChannel(CHANNEL, "Ambient", NotificationManager.IMPORTANCE_MIN));
        startForeground(1, new Notification.Builder(this, CHANNEL)
                .setSmallIcon(android.R.drawable.ic_menu_view)
                .setContentTitle("Ambient").setContentText("Lampu ambient siap").build());
        thread = new Thread(this::loop, "amb-car");
        thread.start();
    }

    @Override public int onStartCommand(Intent i, int flags, int id) { return START_STICKY; }

    @Override public IBinder onBind(Intent i) { return null; }

    @Override public void onDestroy() {
        quit = true;
        synchronized (lock) { lock.notifyAll(); }
        I = null;
        super.onDestroy();
    }

    static SharedPreferences prefs(Context c) { return c.getSharedPreferences("amb", MODE_PRIVATE); }

    // ---- UI entry points -------------------------------------------------------------------------------------

    int base() { return ctx.base; }
    int bri() { return ctx.bri; }
    float tempo() { return ctx.tempo; }
    int cur() { return ctx.cur; }

    void post(Job j) {
        synchronized (lock) { jobs.add(j); lock.notifyAll(); }
    }

    /** Tap on a swatch: becomes the base colour; with no effect running, walk there smoothly. */
    void pickColor(int idx) {
        ctx.base = idx;
        prefs(this).edit().putInt("base", idx).apply();
        if (effect == null) post(car -> {
            car.ensureOn(ctx);
            List<Amb.Step> s = new ArrayList<>();
            for (int v : Amb.path(ctx.cur, idx)) s.add(Amb.set(Amb.SET_COLOR, v, transMs));
            car.run(s);
            ctx.cur = idx;
        });
    }

    /** Same pick but one write, like the stock tap: for comparing in the car. */
    void jumpColor(int idx) {
        ctx.base = idx;
        prefs(this).edit().putInt("base", idx).apply();
        post(car -> { car.ensureOn(ctx); car.run(one(Amb.set(Amb.SET_COLOR, idx, 0))); ctx.cur = idx; });
    }

    void setBri(int lvl) {
        ctx.bri = lvl;
        prefs(this).edit().putInt("bri", lvl).apply();
        post(car -> car.run(one(Amb.set(Amb.SET_BRI, lvl, 0))));
    }

    void setTempo(float t) { ctx.tempo = t; prefs(this).edit().putFloat("tempo", t).apply(); }

    void setTrans(int ms) { transMs = ms; prefs(this).edit().putInt("trans", ms).apply(); }

    void startEffect(String id) {
        Effects.Effect e = Effects.byId(id);
        synchronized (lock) {
            effect = e;
            effectId = e == null ? null : e.id;
            if (e != null) e.start(ctx);
            lock.notifyAll();
        }
        log(this, e == null ? "efek berhenti" : "efek: " + e.name);
        if (e == null) post(car -> {   // back to the user's colour and brightness
            List<Amb.Step> s = new ArrayList<>();
            for (int v : Amb.path(ctx.cur, ctx.base)) s.add(Amb.set(Amb.SET_COLOR, v, transMs));
            s.add(Amb.set(Amb.SET_BRI, ctx.bri, 0));
            car.run(s);
            ctx.cur = ctx.base;
        });
    }

    void unlinkModes() {
        post(car -> {
            List<Amb.Step> s = new ArrayList<>();
            s.add(Amb.merge(Amb.SET_MUSIC, Amb.SET_DRIVE));
            s.add(Amb.set(Amb.SET_MUSIC, 2, 0));
            s.add(Amb.set(Amb.SET_DRIVE, 2, 0));
            car.run(s);
            log(this, "link musik & drive mode dimatikan");
        });
    }

    void power(boolean on) { post(car -> car.run(one(Amb.set(Amb.SET_ON, on ? 1 : 2, 0)))); }

    static List<Amb.Step> one(Amb.Step s) { List<Amb.Step> l = new ArrayList<>(); l.add(s); return l; }

    // ---- probes ----------------------------------------------------------------------------------------------

    /** How long one lshal write costs: 20 writes of the colour already showing (nothing visible changes). */
    void probeLatency() {
        post(car -> {
            long t0 = SystemClock.elapsedRealtime();
            car.sh("true");
            long rt = SystemClock.elapsedRealtime() - t0;
            int c = car.read(Amb.ST_COLOR).getOrDefault(Amb.ST_COLOR, ctx.cur);
            List<Amb.Step> s = new ArrayList<>();
            for (int i = 0; i < 20; i++) s.add(Amb.set(Amb.SET_COLOR, c, 0));
            t0 = SystemClock.elapsedRealtime();
            car.run(s);
            long all = SystemClock.elapsedRealtime() - t0;
            log(this, "LATENSI: adb bolak-balik " + rt + " ms, 1x tulis lshal ~" + (all - rt) / 20 + " ms (20x = " + all + " ms)");
        });
    }

    /** Walk 12 ring steps at 200/100/50/0 ms, reading the colour feedback after every write, then come back. */
    void probeRate() {
        synchronized (lock) { effect = null; effectId = null; }
        post(car -> {
            int start = car.read(Amb.ST_COLOR).getOrDefault(Amb.ST_COLOR, ctx.cur);
            int[] delays = {200, 100, 50, 0};
            for (int d : delays) {
                int sp = Amb.pos(start) < 0 ? 0 : Amb.pos(start);
                List<Integer> sent = new ArrayList<>();
                StringBuilder sc = new StringBuilder("H=" + Amb.HAL + "; ");
                for (int i = 1; i <= 12; i++) {
                    int v = Amb.ringAt(sp + i);
                    sent.add(v);
                    sc.append("lshal debug $H --set ").append(Amb.SET_COLOR).append(" i ").append(v).append(" >/dev/null 2>&1; ");
                    if (d > 0) sc.append("sleep ").append(Amb.secs(d)).append("; ");
                    sc.append("lshal debug $H --get ").append(Amb.ST_COLOR).append(" 2>&1; ");
                }
                sc.append("sleep 0.6; lshal debug $H --get ").append(Amb.ST_COLOR).append(" 2>&1");
                long t0 = SystemClock.elapsedRealtime();
                String out = car.sh(sc.toString());
                long ms = SystemClock.elapsedRealtime() - t0;
                List<Integer> fb = Amb.parseSeq(out, Amb.ST_COLOR);
                int hit = 0;
                for (int v : sent) if (fb.contains(v)) hit++;
                int last = fb.isEmpty() ? -1 : fb.get(fb.size() - 1);
                log(this, "RATE " + d + " ms: " + ms + " ms total, feedback nangkap " + hit + "/12, akhir=" + last
                        + " (target " + sent.get(11) + ")" + (last == sent.get(11) ? " OK" : " MELESET"));
                log(this, "  kirim " + sent + "  fb " + fb);
                List<Amb.Step> back = new ArrayList<>();
                back.add(Amb.set(Amb.SET_COLOR, start, 800));
                car.run(back);
            }
            ctx.cur = start;
            log(this, "RATE selesai. Lihat juga di mobil: di jeda mana warnanya masih kelihatan mulus?");
        });
    }

    // ---- zone matrix (CAN 0x283) -----------------------------------------------------------------------------

    /** zone 1..14 lights alone, 0 = all zones, -1 = release all. Everything leaves in one merged frame. */
    void zone(int zone, int color, int bri) {
        post(car -> {
            int[] props = new int[16];
            for (int z = 1; z <= 14; z++) props[z - 1] = Amb.zoneAuth(z);
            props[14] = Amb.Z_COLOR;
            props[15] = Amb.Z_BRI;
            List<Amb.Step> s = new ArrayList<>();
            s.add(Amb.merge(props));
            for (int z = 1; z <= 14; z++) s.add(Amb.set(Amb.zoneAuth(z), zone == 0 || zone == z ? 1 : 0, 0));
            s.add(Amb.set(Amb.Z_COLOR, zone < 0 ? 0 : color, 0));
            s.add(Amb.set(Amb.Z_BRI, zone < 0 ? 0 : bri, 0));
            car.run(s);
            log(this, "ZONA " + (zone < 0 ? "lepas semua" : zone == 0 ? "semua" : String.valueOf(zone))
                    + " color=" + color + " bri=" + bri + "  -> lampu mana yang berubah?");
        });
    }

    void zoneFade(int zone, boolean on, int stepTime) {
        post(car -> {
            List<Amb.Step> s = new ArrayList<>();
            s.add(Amb.merge(Amb.zoneFade(zone), Amb.Z_FADESTEP));
            s.add(Amb.set(Amb.zoneFade(zone), on ? 1 : 0, 0));
            s.add(Amb.set(Amb.Z_FADESTEP, stepTime, 0));
            car.run(s);
            log(this, "ZONA " + zone + " fade=" + (on ? 1 : 0) + " step=" + stepTime);
        });
    }

    void zoneFlow(boolean on, int mode) {
        post(car -> {
            List<Amb.Step> s = new ArrayList<>();
            s.add(Amb.merge(Amb.Z_FLOW[0], Amb.Z_FLOW[1], Amb.Z_FLOW[2], Amb.Z_FLOWMODE));
            for (int p : Amb.Z_FLOW) s.add(Amb.set(p, on ? 1 : 0, 0));
            s.add(Amb.set(Amb.Z_FLOWMODE, mode, 0));
            car.run(s);
            log(this, "FLOW zona 12-14 " + (on ? "on" : "off") + " mode=" + mode);
        });
    }

    /** After zone tests: release the matrix and send the normal colour, brightness and on again. */
    void restore() {
        zone(-1, 0, 0);
        zoneFlow(false, 0);
        post(car -> {
            List<Amb.Step> s = new ArrayList<>();
            s.add(Amb.merge(Amb.SET_ON, Amb.SET_COLOR));
            s.add(Amb.set(Amb.SET_ON, 1, 0));
            s.add(Amb.set(Amb.SET_COLOR, ctx.base, 0));
            s.add(Amb.set(Amb.SET_BRI, ctx.bri, 0));
            car.run(s);
            ctx.cur = ctx.base;
            log(this, "dipulihkan ke warna " + ctx.base + ", brightness " + ctx.bri);
        });
    }

    // ---- car thread ------------------------------------------------------------------------------------------

    private void loop() {
        long backoff = 2000;
        while (!quit) {
            AdbClient c = null;
            try {
                link = "menghubungkan";
                c = new AdbClient("127.0.0.1", 5555, 8000);
                c.connect(loadOrCreateKey(getFilesDir()), "ambient@headunit", null);
                c.timeout(30_000);
                Car car = new Car(c);
                link = car.root ? "tersambung (root)" : "tersambung (su)";
                log(this, "ADB " + link);
                backoff = 2000;
                refresh(car, true);
                long lastRefresh = SystemClock.elapsedRealtime();
                while (!quit) {
                    Job j;
                    Effects.Effect e;
                    synchronized (lock) {
                        j = jobs.poll();
                        e = effect;
                        if (j == null && e == null) {
                            lock.wait(3000);
                            j = jobs.poll();
                            e = effect;
                        }
                    }
                    if (j != null) {
                        try { j.run(car); } catch (IOException io) { throw io; } catch (Exception ex) { log(this, "gagal: " + ex); }
                        continue;
                    }
                    if (e != null) {
                        if (e.sensors.length > 0) ctx.sensors = car.read(e.sensors);
                        Effects.Chunk k = e.next(ctx);
                        if (!k.steps.isEmpty()) car.run(k.steps);
                        if (k.waitMs > 0) synchronized (lock) { if (jobs.isEmpty() && effect == e) lock.wait(k.waitMs); }
                    }
                    if (SystemClock.elapsedRealtime() - lastRefresh > (e == null ? 3000 : 8000)) {
                        refresh(car, e == null);
                        lastRefresh = SystemClock.elapsedRealtime();
                    }
                }
            } catch (InterruptedException ie) {
                return;
            } catch (Exception ex) {
                link = "putus: " + ex.getMessage();
                log(this, "ADB " + link);
            } finally {
                if (c != null) c.close();
            }
            try { Thread.sleep(backoff); } catch (InterruptedException ie) { return; }
            backoff = Math.min(30_000, backoff * 2);
        }
    }

    /** Read the lamp state. When idle, follow a colour changed elsewhere (stock Settings, voice). */
    private void refresh(Car car, boolean adopt) throws IOException {
        Map<Integer, Integer> m = car.read(Amb.ST_ON, Amb.ST_BRI, Amb.ST_COLOR, Amb.ST_MUSIC, Amb.ST_DRIVE);
        stOn = m.getOrDefault(Amb.ST_ON, -1);
        stBri = m.getOrDefault(Amb.ST_BRI, -1);
        stColor = m.getOrDefault(Amb.ST_COLOR, -1);
        stMusic = m.getOrDefault(Amb.ST_MUSIC, -1);
        stDrive = m.getOrDefault(Amb.ST_DRIVE, -1);
        if (adopt && stColor >= 1 && stColor <= 64) ctx.cur = stColor;
    }

    /** Shell over the ADB link; su when adbd runs as shell. */
    final class Car {
        final AdbClient c;
        final boolean root;

        Car(AdbClient c) throws IOException {
            this.c = c;
            root = "0".equals(c.shell("id -u").trim());
        }

        String sh(String cmd) throws IOException {
            return c.shell(root ? cmd : "su 0 sh -c '" + cmd.replace("'", "'\\''") + "'");
        }

        void run(List<Amb.Step> steps) throws IOException {
            if (steps.isEmpty()) return;
            String out = sh(Amb.script(steps)).trim();
            if (!out.isEmpty()) log(AmbientService.this, "shell: " + out);
        }

        Map<Integer, Integer> read(int... props) throws IOException { return Amb.parse(sh(Amb.getScript(props))); }

        /** Like the stock voice assistant: switch the lamp on first if it is off. */
        void ensureOn(Effects.Ctx x) throws IOException {
            if (stOn == 1) return;
            int on = read(Amb.ST_ON).getOrDefault(Amb.ST_ON, -1);
            if (on != 1) { run(one(Amb.set(Amb.SET_ON, 1, 0))); stOn = 1; }
        }
    }

    // ---- keys and log ----------------------------------------------------------------------------------------

    static KeyPair loadOrCreateKey(File dir) throws Exception {
        File pr = new File(dir, "adbkey.pk8"), pu = new File(dir, "adbkey.x509");
        KeyFactory kf = KeyFactory.getInstance("RSA");
        if (pr.exists() && pu.exists())
            return new KeyPair(kf.generatePublic(new X509EncodedKeySpec(readAll(pu))),
                    kf.generatePrivate(new PKCS8EncodedKeySpec(readAll(pr))));
        KeyPairGenerator g = KeyPairGenerator.getInstance("RSA");
        g.initialize(2048);
        KeyPair kp = g.generateKeyPair();
        writeFile(pr, kp.getPrivate().getEncoded(), false);
        writeFile(pu, kp.getPublic().getEncoded(), false);
        return kp;
    }

    static void log(Context c, String line) {
        String l = new SimpleDateFormat("HH:mm:ss", Locale.US).format(new Date()) + "  " + line;
        synchronized (LOG) {
            LOG.add(l);
            while (LOG.size() > 300) LOG.removeFirst();
        }
        try {
            File f = new File(c.getFilesDir(), "log.txt");
            if (f.length() > 64_000) f.delete();
            writeFile(f, (l + "\n").getBytes("UTF-8"), true);
        } catch (IOException ignored) { }
    }

    static String logText() {
        StringBuilder sb = new StringBuilder();
        synchronized (LOG) { for (int i = LOG.size() - 1; i >= 0; i--) sb.append(LOG.get(i)).append('\n'); }
        return sb.toString();
    }

    static byte[] readAll(File f) throws IOException {
        byte[] b = new byte[(int) f.length()];
        try (FileInputStream in = new FileInputStream(f)) {
            int off = 0, n;
            while (off < b.length && (n = in.read(b, off, b.length - off)) > 0) off += n;
        }
        return b;
    }

    static void writeFile(File f, byte[] b, boolean append) throws IOException {
        try (FileOutputStream o = new FileOutputStream(f, append)) { o.write(b); }
    }
}
