//! A new version of the package, sent by the phone and prepared on the M.I.B. card. Nothing is
//! installed here: the driver starts the installer from the M.I.B. menu, as after a copy by hand.
//!
//! The phone first sends the signed manifest. Only the files it lists are then taken, and each one is
//! hashed as it is written. `mod` is replaced once all of them are there (update.sh).

use crate::process::run_script;
use crate::signature;
use std::fs::File;
use std::io::{Read, Write};
use std::path::PathBuf;
use std::sync::Mutex;

const SCRIPT: &str = include_str!("update.sh");
const MANIFEST: &str = "carplay/manifest.sha256";
const BUILD_INFO: &str = "carplay/build_info.txt";
/// Far above the largest file of a package.
const FILE_BYTES: u64 = 64 * 1024 * 1024;
const PIECE: usize = 64 * 1024;

/// Why something was refused, in a word that the page has a text for.
pub type Refused = &'static str;

pub struct Updates {
    keys: Vec<Vec<u8>>,
    /// When the installed version was built, in UTC.
    installed: Option<String>,
    package: Mutex<Option<Package>>,
}

struct Package {
    card: String,
    folder: PathBuf,
    manifest: String,
    signature: String,
    files: Vec<Entry>,
}

struct Entry {
    hash: String,
    name: String,
    written: bool,
}

impl Updates {
    pub fn new(allowed_signers: &str, build_info: &str) -> Self {
        Self {
            keys: signature::keys(allowed_signers),
            installed: built_at(build_info).map(Into::into),
            package: Mutex::default(),
        }
    }

    /// `off` in a build without a key to check a release with, otherwise the installed version.
    pub fn installed(&self) -> &str {
        if self.keys.is_empty() { "off" } else { self.installed.as_deref().unwrap_or("unknown") }
    }

    /// `text` is the manifest, its signature and build_info.txt, with a NUL between them.
    pub fn begin(&self, text: &str) -> Result<(), Refused> {
        let mut package = self.package.lock().unwrap();
        *package = None;
        let mut parts = text.split('\0');
        let (Some(manifest), Some(signature), Some(build_info), None) =
            (parts.next(), parts.next(), parts.next(), parts.next())
        else {
            return Err("package");
        };
        if !signature::verify(manifest.as_bytes(), signature, &self.keys) {
            return Err("signature");
        }
        let files: Vec<Entry> = manifest.lines().map(entry).collect::<Option<_>>().ok_or("package")?;
        // The signature covers the version through the manifest.
        let hash = hex(&hmac_sha256::Hash::hash(build_info.as_bytes()));
        if !files.iter().any(|file| file.name == BUILD_INFO && file.hash == hash) {
            return Err("package");
        }
        let version = built_at(build_info).ok_or("package")?;
        // An old release stays signed for ever, with its old defects.
        if self.installed.as_deref().is_some_and(|installed| version < installed) {
            return Err("older");
        }
        let card = on_card(&["begin"])?;
        let folder = PathBuf::from(format!("{card}/mod.new"));
        *package =
            Some(Package { card, folder, manifest: manifest.into(), signature: signature.into(), files });
        Ok(())
    }

    /// The content of line `index` of the manifest.
    pub fn receive(&self, index: usize, length: u64, body: &mut impl Read) -> Result<(), Refused> {
        let mut package = self.package.lock().unwrap();
        let package = package.as_mut().ok_or("package")?;
        let file = package.files.get_mut(index).ok_or("package")?;
        if length > FILE_BYTES {
            return Err("package");
        }
        file.written = false;
        let path = package.folder.join(&file.name);
        let hash = write(&path, length, body)?;
        if hash != file.hash {
            let _ = std::fs::remove_file(&path);
            return Err("package");
        }
        file.written = true;
        Ok(())
    }

    /// Puts the package in the place of the previous one.
    pub fn finish(&self) -> Result<(), Refused> {
        let mut current = self.package.lock().unwrap();
        let package = current.as_ref().ok_or("package")?;
        if !package.files.iter().all(|file| file.written) {
            return Err("package");
        }
        for (name, text) in [(format!("{MANIFEST}.sig"), &package.signature), (MANIFEST.into(), &package.manifest)] {
            write(&package.folder.join(name), text.len() as u64, &mut text.as_bytes())?;
        }
        on_card(&["finish", &package.card])?;
        *current = None;
        Ok(())
    }
}

/// Runs a step of update.sh and returns the card it worked on.
fn on_card(step: &[&str]) -> Result<String, Refused> {
    let args: Vec<&str> = [SCRIPT, "update.sh"].iter().chain(step).copied().collect();
    let output = run_script("-c", &args).ok_or("card")?;
    let find = |name: &str| output.lines().rev().find_map(|line| line.strip_prefix(name));
    match find("result=") {
        Some("ready") => Ok(find("card=").unwrap_or_default().into()),
        Some("no_card") => Err("no_card"),
        _ => {
            eprintln!("[companion] update: {output}");
            Err("card")
        }
    }
}

/// Writes a file and returns the hash of what it received.
fn write(path: &PathBuf, length: u64, body: &mut impl Read) -> Result<String, Refused> {
    let card = |error: std::io::Error| {
        eprintln!("[companion] {}: {error}", path.display());
        "card"
    };
    if let Some(folder) = path.parent() {
        std::fs::create_dir_all(folder).map_err(card)?;
    }
    let mut file = File::create(path).map_err(card)?;
    let mut hash = hmac_sha256::Hash::new();
    let mut piece = vec![0; PIECE];
    let mut left = length;
    while left > 0 {
        let wanted = piece.len().min(usize::try_from(left).unwrap_or(PIECE));
        let count = body.read(&mut piece[..wanted]).map_err(|_| "cut")?;
        if count == 0 {
            return Err("cut");
        }
        file.write_all(&piece[..count]).map_err(card)?;
        hash.update(&piece[..count]);
        left -= count as u64;
    }
    file.sync_all().map_err(card)?;
    Ok(hex(&hash.finalize()))
}

/// `HASH  NAME`. Signed or not, a name stays below the package's own folder.
fn entry(line: &str) -> Option<Entry> {
    let (hash, name) = line.split_once("  ")?;
    let plain = |byte: u8| byte.is_ascii_alphanumeric() || b"._-/ +".contains(&byte);
    let inside = name.split('/').all(|part| !matches!(part, "" | "." | ".."));
    (hash.len() == 64 && name.bytes().all(plain) && inside)
        .then(|| Entry { hash: hash.into(), name: name.into(), written: false })
}

/// The time between brackets in `built_at=2026-12-29 09:00 (2026-12-29T08:00:00Z)`: always written
/// the same way, so that the order of the texts is the order of the versions.
fn built_at(build_info: &str) -> Option<&str> {
    let line = build_info.lines().find_map(|line| line.strip_prefix("built_at="))?;
    let time = line.split_once('(')?.1.strip_suffix(')')?;
    let shape: String = time.chars().map(|c| if c.is_ascii_digit() { '0' } else { c }).collect();
    (shape == "0000-00-00T00:00:00Z").then_some(time)
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    const HASH: &str = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";

    #[test]
    fn a_name_stays_in_the_package() {
        assert_eq!(entry(&format!("{HASH}  carplay/root/a b.so")).unwrap().name, "carplay/root/a b.so");
        for bad in ["", "/etc/passwd", "../a", "a/../b", "a//b", "a/", "./a", "a\\b", "a\tb", "c:a", "é"] {
            assert!(entry(&format!("{HASH}  {bad}")).is_none(), "{bad}");
        }
        assert!(entry(&format!("{}  a", &HASH[1..])).is_none());
        assert!(entry(&format!("{HASH} a")).is_none());
    }

    #[test]
    fn reads_the_time_of_the_build() {
        assert_eq!(built_at("built_at=x (2026-12-29T08:00:00Z)\nstamp=1\n"), Some("2026-12-29T08:00:00Z"));
        for bad in ["", "stamp=1", "built_at=2026-12-29 09:00", "built_at=x (2026-12-29T08:00Z)", "built_at=x (now)"] {
            assert!(built_at(bad).is_none(), "{bad}");
        }
    }
}
