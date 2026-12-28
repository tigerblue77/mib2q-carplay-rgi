/*
 * AaClusterView — tells the Android Auto gal hook which cockpit view shows the phone's map, so
 * it can send the phone the matching safe area (aa_hook/aa_uiconfig.c).  The CarPlay hook gets
 * the same decision as CMD_ALT_ZONE; the gal hook is no bus peer.
 *
 * /tmp/aa_cluster_view is one fixed 22-byte record rewritten in place: the view name padded to
 * 8 ("full", "classic", "sport"), then the horizontal shift and the first panel row of plane 99,
 * each right-aligned in 6.  /tmp is /dev/shmem, where a rename can fail, and a fixed length
 * means a concurrent reader never sees a short record.  Plane 99 covers the whole panel and is
 * never moved, so both numbers are 0.
 *
 * Adapted from wasimlhr/mib2q-android-auto-cluster and kamgurgul/mib2q-carplay.
 * Java 1.4.  SPDX-License-Identifier: GPL-3.0-or-later
 */
package com.luka.carplay.aa;

import com.luka.carplay.framework.Log;

import java.io.RandomAccessFile;

public final class AaClusterView {
    public static final String PATH = "/tmp/aa_cluster_view";
    private static final String GEOMETRY = "     0      0\n";

    private AaClusterView() { }

    static String record(boolean small, boolean classic) {
        return (!small ? "full    " : classic ? "classic " : "sport   ") + GEOMETRY;
    }

    /** False when not written; the next view change writes it again. */
    public static boolean publish(boolean small, boolean classic) { return write(PATH, record(small, classic)); }

    static synchronized boolean write(String path, String record) {
        RandomAccessFile f = null;
        try {
            f = new RandomAccessFile(path, "rw");
            f.write(record.getBytes());
            return true;
        } catch (Throwable t) {
            Log.w("AA", "cluster view not written: " + t);
            return false;
        } finally {
            if (f != null) try { f.close(); } catch (Throwable t) { /* ignore */ }
        }
    }
}
