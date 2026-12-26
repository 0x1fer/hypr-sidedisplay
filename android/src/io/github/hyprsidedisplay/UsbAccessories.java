package io.github.hyprsidedisplay;

import android.content.Context;
import android.hardware.usb.UsbAccessory;
import android.hardware.usb.UsbManager;
import android.os.ParcelFileDescriptor;

import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;

/** The computer's accessory and the one {@link UsbLink} of this process. */
final class UsbAccessories {
    /** What the server announces; res/xml/accessory_filter.xml says the same. */
    private static final String MANUFACTURER = "datronicsoft";
    private static final String MODEL = "spacedesk";

    private static UsbLink link; // guarded by the class

    private UsbAccessories() {
    }

    static UsbManager manager(Context context) {
        return (UsbManager) context.getSystemService(Context.USB_SERVICE);
    }

    /** The attached accessory of the computer, or null. */
    static UsbAccessory find(UsbManager manager) {
        UsbAccessory[] attached = manager == null ? null : manager.getAccessoryList();
        if (attached != null) {
            for (UsbAccessory accessory : attached) {
                if (MANUFACTURER.equals(accessory.getManufacturer())
                        && MODEL.equals(accessory.getModel())) {
                    return accessory;
                }
            }
        }
        return null;
    }

    static synchronized UsbLink open(Context context) throws IOException {
        if (link != null && !link.isDead()) {
            return link;
        }
        UsbManager manager = manager(context);
        UsbAccessory accessory = find(manager);
        if (accessory == null) {
            throw new IOException("No computer is attached over USB");
        }
        ParcelFileDescriptor file;
        try {
            file = manager.openAccessory(accessory);
        } catch (RuntimeException e) {
            // no permission, or it was unplugged just now
            throw new IOException("USB access refused: " + e.getMessage());
        }
        if (file == null) {
            throw new IOException("The USB accessory cannot be opened. Close other apps that "
                    + "use it, or plug the cable in again");
        }
        link = new UsbLink(new FileInputStream(file.getFileDescriptor()),
                new FileOutputStream(file.getFileDescriptor()), file);
        return link;
    }

    static synchronized void unplugged() {
        if (link != null) {
            link.close();
            link = null;
        }
    }
}
