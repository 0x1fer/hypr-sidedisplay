package io.github.hyprsidedisplay;

import java.util.ArrayList;
import java.util.List;
import java.util.regex.Pattern;

/** A server address as typed by the user, and the list of recent ones. */
final class Address {
    static final int MAX_RECENT = 5;

    private static final Pattern NAME = Pattern.compile("[A-Za-z0-9_]([A-Za-z0-9_.-]{0,252})");
    private static final Pattern NUMERIC = Pattern.compile("[0-9.]+");
    private static final Pattern IPV6 = Pattern.compile("[0-9A-Fa-f:.]+(%[A-Za-z0-9_.-]+)?");

    final String host;
    final int port;

    private Address(String host, int port) {
        this.host = host;
        this.port = port;
    }

    /**
     * Accepts {@code host}, {@code host:port}, {@code [v6]}, {@code [v6]:port} and a bare IPv6
     * address. Returns null if the text is none of these.
     */
    static Address parse(String text) {
        String s = text.trim();
        String host = s;
        String port = null;
        boolean v6 = false;
        if (s.startsWith("[")) {
            int end = s.indexOf(']');
            if (end < 0) {
                return null;
            }
            host = s.substring(1, end);
            String rest = s.substring(end + 1);
            if (!rest.isEmpty()) {
                if (!rest.startsWith(":")) {
                    return null;
                }
                port = rest.substring(1);
            }
            v6 = true;
        } else if (s.indexOf(':') >= 0) {
            if (s.indexOf(':') == s.lastIndexOf(':')) {
                host = s.substring(0, s.indexOf(':'));
                port = s.substring(s.indexOf(':') + 1);
            } else {
                v6 = true;
            }
        }
        if (v6) {
            // A full address has at least six colons, a shortened one contains "::".
            boolean shape = host.contains("::") || host.chars().filter(c -> c == ':').count() >= 6;
            if (!shape || !IPV6.matcher(host).matches()) {
                return null;
            }
        } else if (NUMERIC.matcher(host).matches()) {
            if (!isIpv4(host)) {
                return null;
            }
        } else if (!NAME.matcher(host).matches()) {
            return null;
        }
        int number = Protocol.DEFAULT_PORT;
        if (port != null) {
            if (!port.matches("[0-9]{1,5}")) {
                return null;
            }
            number = Integer.parseInt(port);
            if (number < 1 || number > 65535) {
                return null;
            }
        }
        return new Address(host, number);
    }

    private static boolean isIpv4(String host) {
        String[] parts = host.split("\\.", -1);
        if (parts.length != 4) {
            return false;
        }
        for (String part : parts) {
            if (part.isEmpty() || part.length() > 3 || Integer.parseInt(part) > 255) {
                return false;
            }
        }
        return true;
    }

    /** Puts {@code entry} first in the newline separated list, without duplicates. */
    static String remember(String stored, String entry) {
        List<String> list = new ArrayList<>();
        list.add(entry.trim());
        for (String old : recent(stored)) {
            if (list.size() < MAX_RECENT && !old.equalsIgnoreCase(entry.trim())) {
                list.add(old);
            }
        }
        return String.join("\n", list);
    }

    static List<String> recent(String stored) {
        List<String> list = new ArrayList<>();
        for (String line : stored.split("\n")) {
            if (!line.isEmpty() && list.size() < MAX_RECENT) {
                list.add(line);
            }
        }
        return list;
    }
}
