package io.github.hyprsidedisplay;

import android.app.Activity;
import android.os.Bundle;

/**
 * Started by Android when the computer's accessory appears. It never shows: a session that is
 * running, over the network too, is only paused for a moment and goes on.
 */
public final class UsbAttachActivity extends Activity {
    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        if (!DisplayActivity.sessionRunning()) {
            startActivity(ConnectActivity.usbSession(this));
        }
        finish(); // required before onResume by Theme.NoDisplay
    }
}
