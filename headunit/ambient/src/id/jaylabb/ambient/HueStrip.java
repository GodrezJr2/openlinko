package id.jaylabb.ambient;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.LinearGradient;
import android.graphics.Paint;
import android.graphics.Shader;
import android.view.MotionEvent;
import android.view.View;

/** Drag strip over every colour the car knows: the ring in slider order, then the two whites. */
final class HueStrip extends View {
    interface OnDrag { void at(int idx, boolean down); }

    static final int[] ORDER = new int[Amb.RING.length + 2];
    static {
        System.arraycopy(Amb.RING, 0, ORDER, 0, Amb.RING.length);
        ORDER[Amb.RING.length] = Amb.WHITE_SOFT;
        ORDER[Amb.RING.length + 1] = Amb.WHITE;
    }

    private final Paint fill = new Paint(Paint.ANTI_ALIAS_FLAG), ring = new Paint(Paint.ANTI_ALIAS_FLAG),
            knob = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final OnDrag drag;
    private int idx = -1;
    private float x;
    private boolean down;

    HueStrip(Context c, OnDrag drag) {
        super(c);
        this.drag = drag;
        ring.setColor(0xFFFFFFFF);
    }

    private float pad() { return getHeight() / 2f; }

    /** Shows a colour picked elsewhere; ignored while a finger is on the strip. */
    void show(int i) {
        if (down || i == idx) return;
        idx = i;
        place();
        invalidate();
    }

    private void place() {
        for (int p = 0; p < ORDER.length; p++)
            if (ORDER[p] == idx) x = pad() + (getWidth() - 2 * pad()) * p / (ORDER.length - 1);
    }

    @Override protected void onSizeChanged(int w, int h, int ow, int oh) {
        int[] cs = new int[ORDER.length];
        for (int i = 0; i < cs.length; i++) cs[i] = 0xFF000000 | Amb.rgb(ORDER[i]);
        fill.setShader(new LinearGradient(pad(), 0, w - pad(), 0, cs, null, Shader.TileMode.CLAMP));
        place();
    }

    @Override protected void onDraw(Canvas c) {
        float r = pad(), in = r * 0.18f;
        c.drawRoundRect(0, in, getWidth(), getHeight() - in, r, r, fill);
        if (idx < 0) return;
        c.drawCircle(x, r, r, ring);
        knob.setColor(0xFF000000 | Amb.rgb(idx));
        c.drawCircle(x, r, r * 0.8f, knob);
    }

    @Override public boolean onTouchEvent(MotionEvent e) {
        int a = e.getActionMasked();
        if (a == MotionEvent.ACTION_DOWN) getParent().requestDisallowInterceptTouchEvent(true);   // else the page scrolls
        boolean end = a == MotionEvent.ACTION_UP || a == MotionEvent.ACTION_CANCEL;
        if (a != MotionEvent.ACTION_DOWN && a != MotionEvent.ACTION_MOVE && !end) return true;
        float w = getWidth() - 2 * pad();
        if (w <= 0) return true;
        if (a != MotionEvent.ACTION_CANCEL) {
            x = Math.max(pad(), Math.min(getWidth() - pad(), e.getX()));
            idx = ORDER[Math.round((x - pad()) / w * (ORDER.length - 1))];
        }
        down = !end;
        drag.at(idx, down);
        invalidate();
        return true;
    }
}
