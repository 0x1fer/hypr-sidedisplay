package io.github.hyprsidedisplay;

/** The pen fields of the protocol extension, computed from what Android reports. */
final class PenData {
    static final int ERASER = 1;
    static final int BUTTON_PRIMARY = 2;
    static final int BUTTON_SECONDARY = 4;
    static final int LEFT_RANGE = 8;

    /** MotionEvent.BUTTON_STYLUS_PRIMARY and BUTTON_STYLUS_SECONDARY. */
    static final int STYLUS_PRIMARY = 0x20;
    static final int STYLUS_SECONDARY = 0x40;

    /** Just short of flat: at exactly 90 degrees the projection is undefined. */
    private static final double MAX_TILT = Math.toRadians(89.9);

    private PenData() {
    }

    static int flags(boolean eraser, int buttonState) {
        return (eraser ? ERASER : 0)
                | ((buttonState & STYLUS_PRIMARY) != 0 ? BUTTON_PRIMARY : 0)
                | ((buttonState & STYLUS_SECONDARY) != 0 ? BUTTON_SECONDARY : 0);
    }

    /**
     * Degrees from the vertical, positive when the pen leans to the right.
     *
     * @param tilt AXIS_TILT: radians from the vertical
     * @param orientation AXIS_ORIENTATION: where the tip points, 0 up, clockwise. The pen leans
     *     the opposite way.
     */
    static float tiltX(float tilt, float orientation) {
        return project(tilt, -Math.sin(orientation));
    }

    /** Like {@link #tiltX}, positive towards the bottom. */
    static float tiltY(float tilt, float orientation) {
        return project(tilt, Math.cos(orientation));
    }

    private static float project(float tilt, double direction) {
        if (!Float.isFinite(tilt) || !Double.isFinite(direction) || tilt <= 0) {
            return 0;
        }
        return (float) Math.toDegrees(Math.atan(Math.tan(Math.min(tilt, MAX_TILT)) * direction));
    }
}
