package com.luka.carplay.core;

import com.luka.carplay.connectivity.CarPlayBtProfileGuard;
import com.luka.carplay.connectivity.CarPlaySettingsUi;
import de.audi.app.terminalmode.SmartphoneManager;
import de.audi.app.terminalmode.device.TMDevice;
import de.audi.app.terminalmode.device.TMDeviceControl;
import de.audi.app.terminalmode.device.TMDeviceID;
import java.io.File;
import java.lang.reflect.Field;
import java.lang.reflect.InvocationHandler;
import java.lang.reflect.Method;
import java.lang.reflect.Proxy;
import java.nio.file.Files;
import org.dsi.ifc.bluetooth.DSIBluetooth;
import org.dsi.ifc.bluetooth.TrustedDevice;
import sun.misc.Unsafe;

/** The HMI half of wireless Android Auto: the setting, which phone the daemon is told to invite,
 *  and what the phone list does with an "aa:" phone. */
public final class WirelessAndroidAutoTest {
    /* Canonical 01:00:AA:00:00:02 is SDK aa:02:00:00:AA:00:01. */
    static final String ANDROID = "01:00:AA:00:00:02";
    static final String ANDROID_KEY = "aa:02:00:00:AA:00:01";
    static final String IPHONE = "02:00:BB:00:00:02";
    static final int HFP = DSIBluetooth.SERVICETYPE_TELEPHONY_HFP;
    static final int A2DP = DSIBluetooth.SERVICETYPE_A2DP_AVRCP_SINK;
    static final StringBuffer calls = new StringBuffer();
    static File policy, settings, ready, aaProbe, cpProbe;

    static void check(boolean ok, String why) {
        if (!ok) throw new AssertionError(why);
    }

    static void write(File f, String text) throws Exception {
        Files.write(f.toPath(), text.getBytes("ISO-8859-1"));
    }

    static String take(File f) throws Exception {
        if (!f.exists()) return null;
        String text = new String(Files.readAllBytes(f.toPath()), "ISO-8859-1");
        f.delete();
        return text;
    }

    static TrustedDevice phone(String mac, int active) {
        TrustedDevice d = new TrustedDevice();
        d.deviceName = "phone";
        d.deviceAddress = mac;
        d.activeServiceTypes = active;
        return d;
    }

    static DSIBluetooth bluetooth() {
        return (DSIBluetooth) Proxy.newProxyInstance(DSIBluetooth.class.getClassLoader(),
            new Class[]{DSIBluetooth.class}, new InvocationHandler() {
                public Object invoke(Object p, Method m, Object[] a) {
                    if (m.getName().equals("requestDisconnectService")) calls.append(a[0]).append(' ');
                    return null;
                }
            });
    }

    static void see(DSIBluetooth dsi, long now, TrustedDevice... phones) {
        CarPlayBtProfileGuard.handleTrustedDevices(dsi, phones, 1, now);
    }

    static void probes(File dir) throws Exception {
        policy = new File(dir, "policy");
        settings = new File(dir, "settings");
        ready = new File(dir, "ready");
        File rfcomm = new File(dir, "rfcomm");
        cpProbe = new File(rfcomm.getPath() + ".probe");
        aaProbe = new File(rfcomm.getPath() + ".aa_probe");
        write(policy, "wireless=1\nknown=bt:02:00:00:BB:00:02\nknown=" + ANDROID_KEY
            + "\ndenied=aa:03:00:00:AA:00:01\n");
        write(settings, "wireless_carplay=1\n");
        write(ready, "1\n");
        CarPlayBtProfileGuard.configurePathsForTest(policy.getPath(), settings.getPath(),
            new File(dir, "fallback").getPath(), rfcomm.getPath(), ready.getPath());
        CarPlayBtProfileGuard.setCarPlayActiveForTest(0);
        DSIBluetooth dsi = bluetooth();

        see(dsi, 100000L, phone(ANDROID, HFP));
        check(take(aaProbe) == null, "off unless the setting says so");
        check(take(cpProbe) == null, "a known Android phone is not asked for CarPlay");

        write(settings, "wireless_carplay=1\nwireless_aa=1\n");
        see(dsi, 101000L, phone(ANDROID, HFP));
        String line = take(aaProbe);
        check(line != null && line.startsWith(ANDROID + " 101000 "), "probe line: " + line);
        see(dsi, 102000L, phone(ANDROID, HFP));
        check(take(aaProbe) == null, "one probe per Bluetooth connection");
        see(dsi, 103000L, phone(ANDROID, 0));
        see(dsi, 104000L, phone(ANDROID, HFP));
        check(take(aaProbe) == null, "a quick reconnect stays inside the cooldown");
        see(dsi, 170000L, phone(ANDROID, 0));
        see(dsi, 171000L, phone(ANDROID, HFP));
        check(take(aaProbe) != null, "a later reconnect is probed again");

        see(dsi, 300000L, phone(IPHONE, HFP), phone("01:00:AA:00:00:03", HFP));
        check(take(aaProbe) == null, "neither a known iPhone nor a refused phone is probed");
        take(cpProbe);

        /* An unknown phone may be an iPhone: ask for CarPlay first, Android Auto on the next pass. */
        TrustedDevice unknown = phone("01:00:AA:00:00:09", HFP);
        see(dsi, 400000L, unknown);
        check(take(cpProbe) != null && take(aaProbe) == null, "CarPlay is asked first");
        see(dsi, 414000L, unknown);
        check(take(cpProbe) == null && take(aaProbe) != null, "then Android Auto");

        /* Delete: silent until the phone disconnects, even if the policy file still lists it. */
        see(dsi, 500000L, phone(ANDROID, 0));
        CarPlayBtProfileGuard.suppressNewProbeForMac(ANDROID_KEY);
        see(dsi, 501000L, phone(ANDROID, HFP));
        check(take(aaProbe) == null && take(cpProbe) == null, "a deleted phone is not probed");
        see(dsi, 502000L, phone(ANDROID, 0));
        see(dsi, 503000L, phone(ANDROID, HFP));
        check(take(cpProbe) != null, "a new connection is an unknown phone again");
        see(dsi, 517000L, phone(ANDROID, HFP));
        check(take(aaProbe) != null, "and it can come back");

        /* During CarPlay the guard drops the iPhone's profiles, never those of an Android phone. */
        CarPlayBtProfileGuard.setCarPlayActiveForTest(1);
        calls.setLength(0);
        see(dsi, 600000L, phone(ANDROID, HFP | A2DP));
        check(calls.length() == 0, "Android phone lost a profile: " + calls);
        check(!CarPlayBtProfileGuard.isBlockedDevice(ANDROID), "Android phone must not be blocked");
        CarPlayBtProfileGuard.configurePathsForTest(null, null, null, null);
    }

    static TMDevice row(String address) {
        return new TMDevice(new TMDeviceID(address, SmartphoneManager.SmartphoneType.ANDROIDAUTO2));
    }

    static void put(Object o, String name, Object value) throws Exception {
        Field f = o.getClass().getDeclaredField(name);
        f.setAccessible(true);
        f.set(o, value);
    }

    static void phoneList(File dir) throws Exception {
        write(policy, "wireless=1\nknown=" + ANDROID_KEY + "\n");
        TransportDevicePolicy.setPolicyPathForTest(policy.getPath());
        /* MD5(D1 18 00 2D || key), computed apart from this code. */
        String digest = TransportDevicePolicy.siWirelessUniqueId(ANDROID_KEY);
        check("dcfc836a1203847ec42138c398c87833".equals(digest), "digest " + digest);
        check(ANDROID_KEY.equals(TransportDevicePolicy.resolveWirelessBtKey(digest)), "digest to key");
        check(ANDROID_KEY.equals(TransportDevicePolicy.resolveWirelessBtKey("aa:02:00:00:aa:00:01")), "key to key");
        check(TransportDevicePolicy.isWirelessAddress(digest), "wireless row");
        check(!TransportDevicePolicy.isWirelessAddress("0123456789abcdef0123456789abcdef"), "USB row");

        /* SI ignores a connect for 2 s after the phone leaves: skip the automatic one. */
        TransportDevicePolicy.observeAaState(digest, TransportDevicePolicy.DSI_STATE_DISCONNECTED, 1000L);
        check(!TransportDevicePolicy.justEndedAa(digest, 1001L), "a phone that was never connected is not held back");
        TransportDevicePolicy.observeAaState(digest, TransportDevicePolicy.DSI_STATE_STARTED, 2000L);
        TransportDevicePolicy.observeAaState(digest, TransportDevicePolicy.DSI_STATE_DISCONNECTED, 5000L);
        check(TransportDevicePolicy.justEndedAa(digest, 5000L), "held back");
        check(TransportDevicePolicy.justEndedAa(digest, 6999L), "held back for 2 s");
        check(!TransportDevicePolicy.justEndedAa(digest, 7000L), "then free");
        check(!TransportDevicePolicy.justEndedAa("other", 5000L), "other phones are not affected");

        Field f = Unsafe.class.getDeclaredField("theUnsafe");
        f.setAccessible(true);
        Unsafe unsafe = (Unsafe) f.get(null);
        final int[] deleted = {0};
        TMDeviceControl.IDeviceControlToDeviceManager manager =
            (TMDeviceControl.IDeviceControlToDeviceManager) Proxy.newProxyInstance(
                TMDeviceControl.class.getClassLoader(),
                new Class[]{TMDeviceControl.IDeviceControlToDeviceManager.class}, new InvocationHandler() {
                    public Object invoke(Object p, Method m, Object[] a) {
                        if (m.getName().equals("deleteMe")) deleted[0]++;
                        return null;
                    }
                });
        TMDeviceControl control = (TMDeviceControl) unsafe.allocateInstance(TMDeviceControl.class);
        TMDevice idle = row(digest);
        put(idle, "connectionState", TMDevice.ConnectionState.ATTACHED);
        put(control, "tmDevice", idle);
        check(!TransportDevicePolicy.shouldIgnoreAutoActivation(idle), "normal row");
        check(TransportDevicePolicy.interceptAttachedDelete(manager, control) && deleted[0] == 1, "Delete removes the row");
        check(TransportDevicePolicy.shouldIgnoreAutoActivation(idle), "a deleted phone does not start by itself");
        TMDevice usb = row("usb-serial");
        put(usb, "connectionState", TMDevice.ConnectionState.ATTACHED);
        put(control, "tmDevice", usb);
        check(!TransportDevicePolicy.interceptAttachedDelete(manager, control) && deleted[0] == 1, "USB keeps the stock Delete");
        TransportDevicePolicy.setPolicyPathForTest(null);
    }

    static void setting() throws Exception {
        check(CarPlaySettingsUi.WIRELESS_AA_DEFAULT == 0 && !CarPlaySettingsUi.isWirelessAaEnabled(), "off by default");
        check("wireless_aa=1\n".equals(CarPlaySettingsUi.formatWirelessAa(1)), "line for the daemon");
        Field carplay = CarPlaySettingsUi.class.getDeclaredField("currentWirelessCarPlay");
        carplay.setAccessible(true);
        carplay.setInt(null, 0);
        check(!CarPlaySettingsUi.isWirelessProjectionEnabled(), "both off: the hotspot is the owner's");
        CarPlaySettingsUi.selectWirelessAa(1);
        check(CarPlaySettingsUi.isWirelessProjectionEnabled(), "Android Auto alone keeps the hotspot");
        CarPlaySettingsUi.selectWirelessAa(0);
        carplay.setInt(null, 1);
    }

    public static void main(String[] args) throws Exception {
        File dir = Files.createTempDirectory("wireless-aa").toFile();
        probes(dir);
        phoneList(dir);
        setting();
        File[] left = dir.listFiles();
        for (int i = 0; i < left.length; i++) left[i].delete();
        dir.delete();
        System.out.println("WirelessAndroidAutoTest: PASS (probe policy, profiles kept, phone list, setting)");
        System.exit(0);
    }
}
