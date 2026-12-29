import java.io.*;
import java.util.*;
import java.util.jar.*;

/** A shared patch JAR must not discard firmware-specific stock behavior.
 * Compare only stock classes that the patch actually replaces, by the hash of their normalized
 * form (StockSignatures.normalized). Each stock is a jar or its list of names. */
public final class JavaStockCompatibilityAudit {
    static Map<String,String> hashes(String stock, Set<String> names) throws Exception {
        if (StockSignatures.isList(stock)) return StockSignatures.read(new File(stock)).hashes;
        Map<String,String> found = new HashMap<>();
        try (JarFile jar = new JarFile(stock)) {
            for (String name : names) {
                JarEntry entry = jar.getJarEntry(name + ".class");
                if (entry != null) found.put(name, StockSignatures.hash(jar.getInputStream(entry)));
            }
        }
        return found;
    }

    public static void main(String[] args) throws Exception {
        if (args.length != 3)
            throw new IllegalArgumentException("reference-stock candidate-stock patch.jar");
        Set<String> names = new TreeSet<>();
        try (JarFile patch = new JarFile(args[2])) {
            for (Enumeration<JarEntry> entries = patch.entries(); entries.hasMoreElements();) {
                String name = entries.nextElement().getName();
                if (name.endsWith(".class")) names.add(name.replace(".class", ""));
            }
        }
        Map<String,String> reference = hashes(args[0], names), candidate = hashes(args[1], names);
        int compared = 0, errors = 0;
        for (String name : names) {
            if (!reference.containsKey(name)) continue;
            compared++;
            if (!reference.get(name).equals(candidate.get(name))) {
                System.err.println("Stock behavior differs: " + name);
                errors++;
            }
        }
        if (compared == 0 || errors != 0)
            throw new AssertionError("Stock compatibility: compared=" + compared + " errors=" + errors);
        System.out.println("Stock compatibility: " + compared + " replaced classes match PASS");
    }
}
