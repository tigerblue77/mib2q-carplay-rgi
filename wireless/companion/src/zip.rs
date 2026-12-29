//! Writes a zip file: a report as the phone downloads it, ready to attach to an issue.
//!
//! Deflate with the fixed codes and a one-entry match table: logs shrink to about a fifth, which is
//! all that is needed here, without a dependency.

const WINDOW: usize = 32 * 1024;
const HASH_BITS: u32 = 15;
const MAX_MATCH: usize = 258;

#[derive(Default)]
pub struct Zip {
    data: Vec<u8>,
    directory: Vec<u8>,
    files: u16,
}

impl Zip {
    pub fn add(&mut self, name: &str, content: &[u8]) {
        let body = deflate(content);
        let mut entry = Vec::new();
        for value in [20u16, 0x0800, 8, 0, 0x21] {
            entry.extend(value.to_le_bytes()); // version, UTF-8 names, deflate, 1980-01-01
        }
        for value in [crc32(content), body.len() as u32, content.len() as u32] {
            entry.extend(value.to_le_bytes());
        }
        entry.extend((name.len() as u16).to_le_bytes());
        entry.extend([0, 0]);

        let offset = self.data.len() as u32;
        self.data.extend(b"PK\x03\x04");
        self.data.extend(&entry);
        self.data.extend(name.as_bytes());
        self.data.extend(body);

        self.directory.extend(b"PK\x01\x02\x14\x00");
        self.directory.extend(&entry);
        self.directory.extend([0; 10]); // comment, disk, attributes
        self.directory.extend(offset.to_le_bytes());
        self.directory.extend(name.as_bytes());
        self.files += 1;
    }

    pub fn finish(mut self) -> Vec<u8> {
        let offset = self.data.len() as u32;
        self.data.extend(&self.directory);
        self.data.extend(b"PK\x05\x06\0\0\0\0");
        self.data.extend(self.files.to_le_bytes());
        self.data.extend(self.files.to_le_bytes());
        self.data.extend((self.directory.len() as u32).to_le_bytes());
        self.data.extend(offset.to_le_bytes());
        self.data.extend([0, 0]);
        self.data
    }
}

pub fn crc32(bytes: &[u8]) -> u32 {
    const TABLE: [u32; 256] = {
        let mut table = [0; 256];
        let mut i = 0;
        while i < 256 {
            let mut crc = i as u32;
            let mut bit = 0;
            while bit < 8 {
                crc = if crc & 1 == 1 { (crc >> 1) ^ 0xEDB8_8320 } else { crc >> 1 };
                bit += 1;
            }
            table[i] = crc;
            i += 1;
        }
        table
    };
    !bytes.iter().fold(!0, |crc, byte| TABLE[((crc ^ *byte as u32) & 0xFF) as usize] ^ (crc >> 8))
}

struct Bits {
    out: Vec<u8>,
    pending: u64,
    count: u32,
}

impl Bits {
    /// Lowest bit first, as for extra bits.
    fn put(&mut self, value: u32, bits: u32) {
        self.pending |= (value as u64) << self.count;
        self.count += bits;
        while self.count >= 8 {
            self.out.push(self.pending as u8);
            self.pending >>= 8;
            self.count -= 8;
        }
    }

    /// Highest bit first, as for Huffman codes.
    fn code(&mut self, code: u32, bits: u32) {
        self.put(code.reverse_bits() >> (32 - bits), bits);
    }

    fn symbol(&mut self, symbol: u32) {
        match symbol {
            0..=143 => self.code(0x30 + symbol, 8),
            144..=255 => self.code(0x190 + symbol - 144, 9),
            256..=279 => self.code(symbol - 256, 7),
            _ => self.code(0xC0 + symbol - 280, 8),
        }
    }

    fn copy(&mut self, length: usize, distance: usize) {
        if length == MAX_MATCH {
            self.symbol(285);
        } else {
            let (code, value, extra) = split(length as u32 - 3, 4);
            self.symbol(257 + code);
            self.put(value, extra);
        }
        let (code, value, extra) = split(distance as u32 - 1, 2);
        self.code(code, 5);
        self.put(value, extra);
    }
}

/// RFC 1951's length and distance codes: `step` codes for each number of extra bits.
fn split(value: u32, step: u32) -> (u32, u32, u32) {
    if value < 2 * step {
        return (value, 0, 0);
    }
    let extra = value.ilog2() - step.ilog2();
    (extra * step + (value >> extra), value & ((1 << extra) - 1), extra)
}

fn deflate(input: &[u8]) -> Vec<u8> {
    let mut bits = Bits { out: Vec::with_capacity(input.len() / 4), pending: 0, count: 0 };
    bits.put(0b011, 3); // last block, fixed codes
    let mut table = vec![usize::MAX; 1 << HASH_BITS];
    let mut at = 0;
    while at < input.len() {
        let mut length = 0;
        let mut from = 0;
        if at + 4 <= input.len() {
            let slot = slot(&input[at..at + 4]);
            from = std::mem::replace(&mut table[slot], at);
            if from != usize::MAX && at - from <= WINDOW {
                length = input[from..].iter().zip(&input[at..]).take(MAX_MATCH).take_while(|(a, b)| a == b).count();
            }
        }
        if length < 4 {
            bits.symbol(input[at] as u32);
            at += 1;
            continue;
        }
        bits.copy(length, at - from);
        for next in at + 1..(at + length).min(input.len().saturating_sub(3)) {
            table[slot(&input[next..next + 4])] = next;
        }
        at += length;
    }
    bits.symbol(256);
    bits.put(0, 7);
    bits.out
}

fn slot(four: &[u8]) -> usize {
    let value = u32::from_le_bytes([four[0], four[1], four[2], four[3]]);
    (value.wrapping_mul(0x9E37_79B1) >> (32 - HASH_BITS)) as usize
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn known_checksum() {
        assert_eq!(crc32(b"123456789"), 0xCBF4_3926);
    }

    #[test]
    fn python_reads_every_file_back() {
        let mut noise = 1u32;
        let mut random = |n: usize| -> Vec<u8> {
            (0..n)
                .map(|_| {
                    noise = noise.wrapping_mul(1_664_525).wrapping_add(1_013_904_223);
                    (noise >> 24) as u8
                })
                .collect()
        };
        let far = random(WINDOW);
        let log: String = (0..20_000).map(|i| format!("{i} [carplay] packet {} ok\n", i * 7919 % 1000)).collect();
        let files: Vec<(&str, Vec<u8>)> = vec![
            ("001/empty.txt", vec![]),
            ("001/short.txt", b"abc".to_vec()),
            ("001/zeros.bin", vec![0; 100_000]),
            ("001/noise.bin", random(70_000)),
            ("001/far.bin", [&far[..], &far[..], &far[..9]].concat()),
            ("001/tmp/\u{e9}t\u{e9}.log", log.clone().into_bytes()),
        ];
        let mut zip = Zip::default();
        for (name, content) in &files {
            zip.add(name, content);
        }
        let zip = zip.finish();
        let base = std::env::temp_dir().join(format!("companion-zip-{}", std::process::id()));
        std::fs::write(&base, zip).unwrap();
        let script = "import sys,zipfile,zlib\nz=zipfile.ZipFile(sys.argv[1])\nassert z.testzip() is None\n\
                      for i in z.infolist(): print(i.filename.encode('unicode_escape').decode(), i.file_size, zlib.crc32(z.read(i)))";
        let output = std::process::Command::new("python3").args(["-c", script]).arg(&base).output().unwrap();
        std::fs::remove_file(&base).unwrap();
        assert!(output.status.success(), "{}", String::from_utf8_lossy(&output.stderr));
        let expected: String = files
            .iter()
            .map(|(name, content)| format!("{} {} {}\n", name.replace('\u{e9}', "\\xe9"), content.len(), crc32(content)))
            .collect();
        assert_eq!(String::from_utf8(output.stdout).unwrap(), expected);
        assert!(deflate(log.as_bytes()).len() * 4 < log.len());
    }
}
