package id.jaylabb.ambient;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.Random;

/**
 * Effects. Each call to next() returns one short chunk (about a second) of writes, run as one script on the
 * head unit, plus how long to wait before asking again. Short chunks keep taps and stop responsive.
 */
final class Effects {
    /** What an effect can see: the colour we last sent, the user's base colour and brightness, tempo 0..1, sensors. */
    static final class Ctx {
        int cur = 19, base = 19, bri = 5;
        float tempo = 0.5f;
        Map<Integer, Integer> sensors;
        final Random rnd = new Random();

        int sensor(int prop, int def) {
            Integer v = sensors == null ? null : sensors.get(prop);
            return v == null ? def : v;
        }
    }

    static final class Chunk {
        final List<Amb.Step> steps = new ArrayList<>();
        int waitMs;

        Chunk color(Ctx c, int idx, int after) {
            steps.add(Amb.set(Amb.SET_COLOR, idx, after));
            c.cur = idx;
            return this;
        }

        Chunk bri(int level, int after) {
            steps.add(Amb.set(Amb.SET_BRI, Math.max(1, Math.min(5, level)), after));
            return this;
        }
    }

    abstract static class Effect {
        final String id, name, desc;
        final int[] sensors;

        Effect(String id, String name, String desc, int... sensors) {
            this.id = id; this.name = name; this.desc = desc; this.sensors = sensors;
        }

        void start(Ctx c) { }

        abstract Chunk next(Ctx c);
    }

    static float lerp(float a, float b, float t) { return a + (b - a) * t; }

    /** Walk toward target one ring step at a time, at most 'max' steps in this chunk. */
    static void walk(Chunk k, Ctx c, int target, int stepMs, int max) {
        List<Integer> p = Amb.path(c.cur, target);
        for (int i = 0; i < p.size() && i < max; i++) k.color(c, p.get(i), stepMs);
    }

    static int stepsFor(int stepMs) { return Math.max(1, 1100 / Math.max(1, stepMs)); }

    static final List<Effect> ALL = new ArrayList<>();

    static Effect byId(String id) {
        for (Effect e : ALL) if (e.id.equals(id)) return e;
        return null;
    }

    static {
        // Aurora: wanders slowly a few hues either side of the base colour. Subtle, never the same twice.
        ALL.add(new Effect("aurora", "Aurora", "Pelan berkelana di sekitar warna dasar") {
            int target;
            @Override void start(Ctx c) { target = c.base; }
            @Override Chunk next(Ctx c) {
                Chunk k = new Chunk();
                int bp = Amb.pos(c.base);
                if (bp < 0) bp = Amb.pos(19);
                if (c.cur == target) target = Amb.ringAt(bp + c.rnd.nextInt(13) - 6);
                walk(k, c, target, 0, 1);
                k.waitMs = (int) lerp(3200, 500, c.tempo);
                return k;
            }
        });

        // Breathe: brightness 5 -> 1 -> 5 on the base colour (the car only has 5 levels).
        ALL.add(new Effect("breathe", "Napas", "Terang-redup pelan, warna tetap") {
            int lvl = 5, dir = -1;
            @Override void start(Ctx c) { lvl = 5; dir = -1; }
            @Override Chunk next(Ctx c) {
                Chunk k = new Chunk();
                if (c.cur != c.base) walk(k, c, c.base, 60, 64);
                int per = (int) lerp(900, 220, c.tempo);
                for (int i = 0; i < 2; i++) {
                    lvl += dir;
                    if (lvl <= 1) { lvl = 1; dir = 1; }
                    if (lvl >= 5) { lvl = 5; dir = -1; }
                    k.bri(lvl, per * (lvl == 1 || lvl == 5 ? 2 : 1));
                }
                return k;
            }
        });

        // Rainbow: the full ring, round and round.
        ALL.add(new Effect("rainbow", "Pelangi", "Muter semua warna terus") {
            @Override Chunk next(Ctx c) {
                Chunk k = new Chunk();
                int step = (int) lerp(450, 50, c.tempo), p = Amb.pos(c.cur);
                if (p < 0) p = 0;
                for (int i = 1; i <= stepsFor(step); i++) k.color(c, Amb.ringAt(p + i), step);
                return k;
            }
        });

        // Ping-pong: base to its opposite hue and back, resting at each end.
        ALL.add(new Effect("pingpong", "Dua Arah", "Bolak-balik warna dasar dan lawannya") {
            boolean out = true;
            @Override void start(Ctx c) { out = true; }
            @Override Chunk next(Ctx c) {
                Chunk k = new Chunk();
                int bp = Amb.pos(c.base) < 0 ? Amb.pos(19) : Amb.pos(c.base);
                int target = out ? Amb.ringAt(bp + Amb.RING.length / 2) : Amb.ringAt(bp);
                int step = (int) lerp(400, 60, c.tempo);
                walk(k, c, target, step, stepsFor(step));
                if (c.cur == target) { out = !out; k.waitMs = (int) lerp(2500, 600, c.tempo); }
                return k;
            }
        });

        // Candle: warm oranges with a restless flicker of hue and brightness.
        ALL.add(new Effect("candle", "Lilin", "Oranye hangat yang berkedip kayak api") {
            final int[] warm = {46, 45, 44, 43, 42, 41};
            @Override Chunk next(Ctx c) {
                Chunk k = new Chunk();
                float t = c.tempo;
                for (int i = 0; i < 5; i++) {
                    int after = (int) lerp(260, 70, t) + c.rnd.nextInt(120);
                    if (c.rnd.nextInt(3) == 0) k.bri(3 + c.rnd.nextInt(3), after);
                    else k.color(c, warm[c.rnd.nextInt(warm.length)], after);
                }
                return k;
            }
        });

        // Speed: teal when parked, through blue and purple to red at 120 km/h.
        ALL.add(new Effect("speed", "Kecepatan", "Teal pas diam, merah makin kencang", Amb.SPEED) {
            @Override Chunk next(Ctx c) {
                Chunk k = new Chunk();
                int kmh = Math.max(0, c.sensor(Amb.SPEED, 0));
                int from = Amb.pos(19), span = Amb.RING.length - from; // 19 ... 50, then wraps to 3 (red)
                int target = Amb.ringAt(from + Math.round(span * Math.min(1f, kmh / 120f)));
                walk(k, c, target, 120, 8);
                k.waitMs = k.steps.isEmpty() ? 500 : 0;
                return k;
            }
        });

        // Battery: red when low, orange and yellow, green when full.
        ALL.add(new Effect("battery", "Baterai", "Merah pas SOC rendah, hijau pas penuh", Amb.SOC) {
            @Override Chunk next(Ctx c) {
                Chunk k = new Chunk();
                float soc = Math.max(0, Math.min(10000, c.sensor(Amb.SOC, 5000))) / 10000f;
                int target = Amb.ringAt(Math.round(Amb.pos(1) * soc)); // ring 0 = red(3) ... pos(1) = green
                walk(k, c, target, 150, 8);
                k.waitMs = k.steps.isEmpty() ? 3000 : 0;
                return k;
            }
        });

        // Welcome: sits on the base colour; a door opening sends a fast rainbow sweep round the cabin, then back.
        ALL.add(new Effect("welcome", "Sambut Pintu", "Pintu dibuka: sapuan pelangi cepat", Amb.DOORS) {
            boolean wasOpen, primed;
            @Override void start(Ctx c) { primed = false; }
            @Override Chunk next(Ctx c) {
                Chunk k = new Chunk();
                boolean open = false;
                for (int d : Amb.DOORS) if (c.sensor(d, 0) != 0) open = true;
                if (primed && open && !wasOpen) {
                    k.bri(5, 0);
                    int p = Amb.pos(c.cur) < 0 ? 0 : Amb.pos(c.cur);
                    for (int i = 1; i <= Amb.RING.length; i++) k.color(c, Amb.ringAt(p + i), 35);
                    walk(k, c, c.base, 35, 64);
                    k.bri(c.bri, 0);
                } else if (c.cur != c.base) {
                    walk(k, c, c.base, 80, 12);
                } else {
                    k.waitMs = 600;
                }
                wasOpen = open;
                primed = true;
                return k;
            }
        });
    }

    private Effects() { }
}
