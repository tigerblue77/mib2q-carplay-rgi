import java.io.*;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.*;
import java.util.jar.*;
import java.util.zip.*;
import org.objectweb.asm.*;
import org.objectweb.asm.tree.*;

/** The stock classes of one train as a list of names, for a train whose jar is not in java_stock/.
 *
 * Usage: StockSignatures stock.jar train list.sigs.gz
 *
 * The list holds what the audits read and nothing else: no instruction, no string, no constant
 * value, no resource. It is plain text, sorted, one line each:
 *   C access name super interfaces hash    a class; "-" for no super class or interface;
 *                                          hash = 128 bits of the SHA-256 of its normalized form
 *   F access name descriptor               a field of that class
 *   M access name descriptor               a method of that class
 *   R use owner name descriptor         a member that the code of that class uses: s or i
 *                                          (static or not), then m or f (method or field)
 * Unusual characters in a name are written as %XXXX, an empty name as %. Uses of java.* are left
 * out: the patch does not replace the class library. */
public final class StockSignatures {
    static final String HEADER = "# stock signatures v1", SUFFIX = ".sigs.gz";

    final Map<String,ClassNode> classes = new LinkedHashMap<>();
    final Map<String,List<String[]>> uses = new HashMap<>();
    final Map<String,String> hashes = new HashMap<>();
    String train;

    static boolean isList(String path) { return path.endsWith(SUFFIX); }

    /** Removes the differences that versions of jxe2jar make: debug data, frames, trailing and
     * padding NOPs, classfile version, synthetic flags and the order of InnerClasses. Instructions,
     * members, constants, access rights and exception handlers stay part of the comparison. */
    static byte[] normalized(InputStream source) throws IOException {
        ClassNode c = new ClassNode();
        try (InputStream input = source) {
            new ClassReader(input).accept(c, ClassReader.SKIP_DEBUG | ClassReader.SKIP_FRAMES);
        }
        c.version = Opcodes.V1_5;
        c.access &= ~Opcodes.ACC_SYNTHETIC;
        for (FieldNode f : c.fields) f.access &= ~Opcodes.ACC_SYNTHETIC;
        for (MethodNode m : c.methods) {
            m.access &= ~Opcodes.ACC_SYNTHETIC;
            for (AbstractInsnNode n : m.instructions.toArray())
                if (n.getOpcode() == Opcodes.NOP) m.instructions.remove(n);
        }
        for (InnerClassNode i : c.innerClasses) i.access &= ~Opcodes.ACC_SYNTHETIC;
        Collections.sort(c.innerClasses, new Comparator<InnerClassNode>() {
            public int compare(InnerClassNode a, InnerClassNode b) { return a.name.compareTo(b.name); }
        });
        ClassWriter writer = new ClassWriter(0);
        c.accept(writer);
        return writer.toByteArray();
    }

    static String hash(InputStream source) throws Exception {
        byte[] digest = MessageDigest.getInstance("SHA-256").digest(normalized(source));
        StringBuilder text = new StringBuilder();
        for (int i = 0; i < 16; i++) text.append(String.format("%02x", digest[i]));
        return text.toString();
    }

    /** One word: stock has members with an empty name, and other names may hold a separator. */
    static String escape(String name) {
        if (name.isEmpty() || name.equals("-")) return name.isEmpty() ? "%" : "%002d";
        StringBuilder text = new StringBuilder();
        for (char c : name.toCharArray())
            text.append(c <= ' ' || c == '%' || c == ',' || c > '~' ? String.format("%%%04x", (int)c) : String.valueOf(c));
        return text.toString();
    }

    static String unescape(String text) {
        if (text.equals("%")) return "";
        StringBuilder name = new StringBuilder();
        for (int i = 0; i < text.length(); i++) {
            if (text.charAt(i) != '%') { name.append(text.charAt(i)); continue; }
            name.append((char)Integer.parseInt(text.substring(i + 1, i + 5), 16)); i += 4;
        }
        return name.toString();
    }

    static void write(File jar, String train, File list) throws Exception {
        if (!train.matches("MHI2Q_[A-Z0-9]+_[A-Z0-9]+_[A-Z0-9]+")) throw new IllegalArgumentException("not a train name: " + train);
        int count = 0;
        try (JarFile stock = new JarFile(jar); Writer out = new OutputStreamWriter(
                new GZIPOutputStream(new FileOutputStream(list)) {{ def.setLevel(9); }}, StandardCharsets.UTF_8)) {
            out.write(HEADER + "\n# train " + train + "\n");
            TreeSet<String> names = new TreeSet<>();
            for (Enumeration<JarEntry> e = stock.entries(); e.hasMoreElements();) names.add(e.nextElement().getName());
            for (String name : names) {
                if (!name.endsWith(".class")) continue;
                ClassNode c = JavaStockLinkageAudit.read(stock.getInputStream(stock.getJarEntry(name)));
                if (!name.equals(c.name + ".class")) continue;   // not loadable under this name
                StringBuilder interfaces = new StringBuilder();
                for (String type : c.interfaces) interfaces.append(interfaces.length() == 0 ? "" : ",").append(escape(type));
                out.write("C " + c.access + " " + escape(c.name) + " " + (c.superName == null ? "-" : escape(c.superName))
                    + " " + (c.interfaces.isEmpty() ? "-" : interfaces) + " " + hash(stock.getInputStream(stock.getJarEntry(name))) + "\n");
                Set<String> members = new TreeSet<>(), uses = new TreeSet<>();
                for (FieldNode f : c.fields) members.add("F " + f.access + " " + escape(f.name) + " " + escape(f.desc));
                for (MethodNode m : c.methods) {
                    members.add("M " + m.access + " " + escape(m.name) + " " + escape(m.desc));
                    for (AbstractInsnNode n : m.instructions) {
                        String[] use = JavaStockLinkageAudit.use(n);
                        if (use != null && !library(use[1]))
                            uses.add("R " + use[0] + " " + escape(use[1]) + " " + escape(use[2]) + " " + escape(use[3]));
                    }
                }
                for (String line : members) out.write(line + "\n");
                for (String line : uses) out.write(line + "\n");
                count++;
            }
            if (count == 0) throw new IOException("no class in " + jar);
            // A list cut short by a failed copy must not pass for a train with fewer classes.
            out.write("# end " + count + "\n");
        }
    }

    static boolean library(String name) { return name.startsWith("java/") || name.startsWith("["); }

    static StockSignatures read(File list) throws IOException {
        StockSignatures s = new StockSignatures();
        ClassNode c = null; boolean ended = false;
        try (BufferedReader in = new BufferedReader(new InputStreamReader(
                new GZIPInputStream(new FileInputStream(list)), StandardCharsets.UTF_8))) {
            if (!HEADER.equals(in.readLine())) throw new IOException(list + ": not a stock signature list of this version");
            for (String line; (line = in.readLine()) != null;) {
                String[] f = line.split(" ");
                if (ended) throw new IOException(list + ": text after the end");
                if (line.startsWith("# train ") && f.length == 3 && s.train == null) s.train = f[2];
                else if (line.startsWith("# end ")) ended = line.equals("# end " + s.classes.size());
                else if (f[0].equals("C") && f.length == 6) {
                    c = new ClassNode(); c.access = Integer.parseInt(f[1]); c.name = unescape(f[2]);
                    c.superName = f[3].equals("-") ? null : unescape(f[3]);
                    if (!f[4].equals("-")) for (String type : f[4].split(",")) c.interfaces.add(unescape(type));
                    if (s.classes.put(c.name, c) != null) throw new IOException(list + ": " + c.name + " twice");
                    s.hashes.put(c.name, f[5]); s.uses.put(c.name, new ArrayList<String[]>());
                } else if (f[0].equals("F") && f.length == 4 && c != null)
                    c.fields.add(new FieldNode(Integer.parseInt(f[1]), unescape(f[2]), unescape(f[3]), null, null));
                else if (f[0].equals("M") && f.length == 4 && c != null)
                    c.methods.add(new MethodNode(Integer.parseInt(f[1]), unescape(f[2]), unescape(f[3]), null, null));
                else if (f[0].equals("R") && f.length == 5 && c != null)
                    s.uses.get(c.name).add(new String[] {f[1], unescape(f[2]), unescape(f[3]), unescape(f[4])});
                else throw new IOException(list + ": unexpected line: " + line);
            }
        }
        if (!ended || s.train == null) throw new IOException(list + ": incomplete");
        return s;
    }

    public static void main(String[] args) throws Exception {
        if (args.length != 3 || !isList(args[2])) throw new IllegalArgumentException("stock.jar train list" + SUFFIX);
        File part = new File(args[2] + ".part");
        write(new File(args[0]), args[1], part);
        StockSignatures written = read(part);
        if (!part.renameTo(new File(args[2]))) throw new IOException("cannot write " + args[2]);
        System.out.println(args[2] + ": " + written.classes.size() + " classes of " + written.train);
    }
}
