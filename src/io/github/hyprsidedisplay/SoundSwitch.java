package io.github.hyprsidedisplay;

/**
 * Whether sound should be playing: the user asked for it and the app is in front. Starts off
 * and is not remembered, since it changes the computer's audio output. Not thread safe (UI
 * thread).
 */
final class SoundSwitch {
    interface Output {
        void start();

        /** @param tellComputer false if the computer refused and so has nothing to stop */
        void stop(boolean tellComputer);
    }

    private final Output output;
    private boolean wanted;
    private boolean foreground;
    private boolean running;

    SoundSwitch(Output output) {
        this.output = output;
    }

    boolean wanted() {
        return wanted;
    }

    void set(boolean on) {
        wanted = on;
        apply();
    }

    void foreground(boolean in) {
        foreground = in;
        apply();
    }

    /** The computer refused. False if the user had switched sound off meanwhile. */
    boolean refused() {
        if (!wanted) {
            return false;
        }
        wanted = false;
        if (running) {
            running = false;
            output.stop(false);
        }
        return true;
    }

    private void apply() {
        boolean run = wanted && foreground;
        if (run == running) {
            return;
        }
        running = run;
        if (run) {
            output.start();
        } else {
            output.stop(true);
        }
    }
}
